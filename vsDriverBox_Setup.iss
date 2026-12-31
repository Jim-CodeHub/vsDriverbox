; vsDriverBox Installation Script for Inno Setup
; To build the installer:
; 1. Run 'pyinstaller vsDriverBox.spec'
; 2. Open this .iss file in Inno Setup and Compile

#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif

#ifndef AppSourceDir
  #define AppSourceDir "dist\vsDriverBox"
#endif

[Setup]
AppId={{D3B3A5E1-7B8C-4F9D-A5B2-C1D2E3F4G5H6}
AppName=Vision Driver Box
AppVersion={#AppVersion}
AppPublisher=Jim
DefaultDirName={commonpf}\VisionDriverBox
DefaultGroupName=Vision Driver Box
OutputDir=setup_exe
OutputBaseFilename=vsDriverBox_Setup_{#AppVersion}
Compression=lzma
SolidCompression=yes
PrivilegesRequired=admin
SetupIconFile=src\icon\State_Standby.ico

[Languages]
Name: "chinesesimplified"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "startup"; Description: "开机自动启动"; GroupDescription: "启动选项:"; Flags: checkedonce

[Files]
; Source from the 'dist' folder created by PyInstaller
Source: "{#AppSourceDir}\*"; DestDir: "{app}"; Excludes: "\log\*,\src\.syscfg,\_internal\calib\*,\calib\*"; Flags: ignoreversion recursesubdirs createallsubdirs
; Keep both existing site files. Do not install a single default into a partial pair.
Source: "{#AppSourceDir}\_internal\calib\*.yaml"; DestDir: "{app}\_internal\calib"; Flags: ignoreversion onlyifdoesntexist uninsneveruninstall; Check: InstallDefaultPair
; Protect configuration file from being overwritten during upgrade
Source: "src\.syscfg"; DestDir: "{app}\src"; Flags: ignoreversion onlyifdoesntexist uninsneveruninstall

[Icons]
Name: "{group}\Vision Driver Box"; Filename: "{app}\vsDriverBox.exe"; AppUserModelID: "vsDriverBox.v1"
Name: "{commondesktop}\Vision Driver Box"; Filename: "{app}\vsDriverBox.exe"; Tasks: desktopicon; AppUserModelID: "vsDriverBox.v1"

[Registry]
; Auto-start on boot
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
