; vsDriverBox Tier 3 GPU (CUDA) Installation Script for Inno Setup

#ifndef AppVersion
  #define AppVersion "1.2.1_R3_20261229_TIER3_GPU"
#endif

#ifndef AppSourceDir
  #define AppSourceDir "dist_tier3_gpu\vsDriverBox_Tier3GPU"
#endif

[Setup]
AppId={{D3B3A5E1-7B8C-4F9D-A5B2-C1D2E3F4G5H6}
AppName=Vision Driver Box (Tier3 GPU)
AppVersion={#AppVersion}
AppPublisher=Jim
DefaultDirName={commonpf}\VisionDriverBox
DefaultGroupName=Vision Driver Box
OutputDir=setup_exe_tier3_gpu
OutputBaseFilename=vsDriverBox_Setup_{#AppVersion}
Compression=lzma/fast
SolidCompression=no
DiskSpanning=yes
DiskSliceSize=1900000000
SlicesPerDisk=4
PrivilegesRequired=admin
SetupIconFile=src\icon\State_Standby.ico

[Languages]
Name: "chinesesimplified"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "startup"; Description: "开机自动启动"; GroupDescription: "启动选项:"; Flags: checkedonce

[Files]
Source: "{#AppSourceDir}\*"; DestDir: "{app}"; Excludes: "\log\*,\src\.syscfg,\_internal\calib\*,\calib\*"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#AppSourceDir}\_internal\calib\*.yaml"; DestDir: "{app}\_internal\calib"; Flags: ignoreversion onlyifdoesntexist uninsneveruninstall; Check: InstallDefaultPair
Source: "src\.syscfg"; DestDir: "{app}\src"; Flags: ignoreversion onlyifdoesntexist uninsneveruninstall

[Icons]
Name: "{group}\Vision Driver Box"; Filename: "{app}\vsDriverBox.exe"; AppUserModelID: "vsDriverBox.v1"
Name: "{commondesktop}\Vision Driver Box"; Filename: "{app}\vsDriverBox.exe"; Tasks: desktopicon; AppUserModelID: "vsDriverBox.v1"

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "vsDriverBox"; ValueData: """{app}\vsDriverBox.exe"""; Tasks: startup

[Run]
Filename: "{app}\vsDriverBox.exe"; Description: "{cm:LaunchProgram,Vision Driver Box}"; Flags: nowait postinstall skipifsilent

[Code]
var
  NeedDefaults: Boolean;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssInstall then
    NeedDefaults := not FileExists(ExpandConstant('{app}\_internal\calib\4_final_calib.yaml'))
                and not FileExists(ExpandConstant('{app}\_internal\calib\5_final_calib.yaml'));
end;

function InstallDefaultPair: Boolean;
begin
  Result := NeedDefaults;
end;
