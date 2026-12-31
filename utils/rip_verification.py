"""Explicit offline RIP/UI self-test. Uses ephemeral loopback ports, never devices."""
from pathlib import Path
import argparse
import hashlib
import json
import socket
import struct
import sys
import threading
import time


def _frame(index, fmt, bits):
    width, height, colors = 21259, 834 + index % 3, 4
    row_bytes = (width * bits + 7) // 8
    header = bytearray(280 if fmt == 'new' else 48)
    if fmt == 'new':
        struct.pack_into('<6I', header, 0, 600, 300, width, height, bits, colors)
        struct.pack_into('<64I', header, 24, *range(64))
        struct.pack_into('<I', header, 44, 3)
    else:
        struct.pack_into('<8I', header, 0, 0x5555, 600, 300,
                         row_bytes, height, width, bits, colors)
    n = height * colors * row_bytes
    seed = bytes((j + index * 29) % 256 for j in range(256))
    body = (seed * ((n + 255) // 256))[:n]
    return bytes(header), body


def transfer(printer_class, folder, transport, fmt, bits, count=4, mode=None):
    folder.mkdir(parents=True, exist_ok=False)
    hot = folder / 'hot'
    hot.mkdir()
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(('127.0.0.1', 0))
    listener.listen(1)
    listener.settimeout(10)
    received = hashlib.sha256()
    total = [0]
    lock = threading.Lock()
    errors = []
    logs = []
    expected = hashlib.sha256()
    wanted = 0
    frames = []
    connection = []
    def receive():
        try:
            conn, _ = listener.accept()
            connection.append(conn)
            with conn:
                conn.settimeout(10)
                while True:
                    b = conn.recv(1024 * 1024)
                    if not b:
                        break
                    with lock:
                        received.update(b)
                        total[0] += len(b)
        except Exception as exc:
            errors.append(repr(exc))
    receiver = threading.Thread(target=receive, daemon=True)
    receiver.start()
    p = printer_class(listen_mode=mode or ('hot_' if transport == 'hot' else 'tcp_') + fmt,
                      listen_ip='127.0.0.1', listen_port=0, listen_dir=str(hot),
                      target_ip='127.0.0.1', target_port=listener.getsockname()[1],
                      target_delay=0, print_length=25400, log_cb=logs.append)
    started = time.perf_counter()
    try:
        ok, error = p.start()
        assert ok, error
        for index in range(count):
            # Construct each frame only after the previous one reached the receiver.
            header, body = _frame(index, fmt, bits)
            if index == 0:
                h = bytearray(header)
                struct.pack_into('<I', h, 12 if fmt == 'new' else 16, 300000)
                expected.update(h)
                wanted += len(h)
            expected.update(body)
            wanted += len(body)
            begin = time.perf_counter()
            if transport == 'hot':
                # Test actual directory monitoring including .PRT, partial headers,
                # growing files, and sequential release, without using start cleanup
                # on any directory except this newly-created test directory.
                path = hot / (str(index) + ('.PRT' if fmt == 'new' else '.prn'))
                with path.open('wb') as f:
                    f.write(header[:7]); f.flush()
                    f.write(header[7:]); f.write(body); f.flush()
            else:
                with socket.create_connection(p.server_socket.getsockname(), timeout=10) as client:
                    client.sendall(header[:7])
                    client.sendall(header[7:])
                    client.sendall(body)
                    client.shutdown(socket.SHUT_WR)
            deadline = time.perf_counter() + 15
            while True:
                with lock:
                    n = total[0]
                if n >= wanted:
                    break
                if errors or not p.running or time.perf_counter() > deadline:
                    raise AssertionError((n, wanted, errors, logs[-8:]))
                time.sleep(.001)
            assert n == wanted
            frames.append(dict(index=index, body_bytes=len(body),
                               input_to_receiver_s=time.perf_counter()-begin))
            del body
        with lock:
            assert received.hexdigest() == expected.hexdigest()
        assert not any('ERROR' in line for line in logs), logs
        return dict(transport=transport, format=fmt, bits=bits, count=count,
                    bytes=total[0], sha256=received.hexdigest(), exact=True,
                    frames=frames, mean_transfer_s=sum(x['input_to_receiver_s'] for x in frames)/count,
                    wall_s=time.perf_counter()-started,
                    note='target_delay=0 in this isolated throughput test; production configured delay unchanged')
    finally:
        p.stop()
        receiver.join(3)
        listener.close()
        for name in ('accept_thread','hot_folder_thread','forward_thread'):
            thread = getattr(p,name,None)
            if thread:
                thread.join(2)
        (folder/'log.txt').write_text('\n'.join(logs), encoding='utf-8')


def verify_ui(folder):
    """Real Tk widgets with isolated config/dialogs; never start camera or relay."""
    import copy
    import tkinter as tk
    from unittest.mock import patch
    from ui.config.config import ConfigUI, config_context, translator
    original = copy.deepcopy(config_context.config)
    oldlang = translator.get_language()
    host = tk.Tk()
    host.withdraw()
    results = []
    errors = []
    cfgfile = folder/'roundtrip.cfg'
    try:
        for language in ('zh_CN','en_US','vi_VN'):
            translator.set_language(language)
            config_context.config = copy.deepcopy(original)
            config_context.config['listen_mode'] = '热文件夹'
            ui = ConfigUI(host)
            ui.root.withdraw()
            ui.root.update_idletasks()
            assert ui._listen_mode_value(ui.entries['listen_mode'].get()) == 'hot_old'
            assert ui.entries['calib_file_false']
            for mode in ('tcp_old','tcp_new','hot_old','hot_new'):
                ui.entries['listen_mode'].set(ui.listen_mode_labels[mode])
                ui._on_listen_mode_change(None)
                assert str(ui.entries['data_listen_port'].cget('state')) == ('disabled' if mode.startswith('hot') else 'normal')
                assert str(ui.entries['data_listen_dir'].cget('state')) == ('normal' if mode.startswith('hot') else 'disabled')
                with patch('ui.config.config.filedialog.asksaveasfilename',return_value=str(cfgfile)), \
                     patch('ui.config.config.filedialog.askopenfilename',return_value=str(cfgfile)), \
                     patch('ui.config.config.messagebox.showinfo'), \
                     patch('ui.config.config.messagebox.showerror',side_effect=lambda *a,**kw:errors.append(str(a))):
                    ui.export_config()
                    saved = json.loads(cfgfile.read_text(encoding='utf-8'))
                    assert saved['data']['listen_mode'] == mode
                    ui.entries['listen_mode'].set(ui.listen_mode_labels['tcp_old'])
                    ui.import_config()
                    assert ui._listen_mode_value(ui.entries['listen_mode'].get()) == mode
                results.append(dict(language=language, mode=mode, export_import=True, controls=True))
            # Saving persists canonical IDs and retains calibration validation.
            captured = []
            with patch.object(config_context,'save',side_effect=lambda data:captured.append(data) or True), \
                 patch.object(config_context,'notify_all'), \
                 patch('ui.config.config.messagebox.showinfo'):
                ui.save_config()
            assert captured[0]['listen_mode']=='hot_new'
            assert captured[0]['cal_sel']=='new'
        assert not errors, errors
        return results
    finally:
        config_context.config = original
        translator.set_language(oldlang)
        host.destroy()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--offline-verify-rip', action='store_true', required=True)
    parser.add_argument('--result', type=Path, required=True)
    parser.add_argument('--ui', action='store_true')
    args = parser.parse_args()
    if args.result.exists():
        raise FileExistsError(args.result)
    args.result.parent.mkdir(parents=True, exist_ok=True)
    from drivers.Printer import Printer
    report = dict(frozen=bool(getattr(sys,'frozen',False)), hardware=False, cases=[], error=None)
    try:
        for transport in ('tcp','hot'):
            for fmt,bits in [('old',1),('new',1),('new',2)]:
                report['cases'].append(transfer(Printer,args.result.parent/f'{transport}_{fmt}_{bits}',transport,fmt,bits))
        if args.ui:
            report['ui'] = verify_ui(args.result.parent)
        report['passed'] = True
    except Exception as exc:
        report['error'] = repr(exc)
        raise
    finally:
        args.result.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')


if __name__ == '__main__':
    main()
