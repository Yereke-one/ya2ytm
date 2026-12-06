; Установщик для Windows (Inno Setup 6). Собирается в GitHub Actions:
;   iscc /DMyAppVersion=1.2.3 packaging\windows\ya2ytm.iss
#ifndef MyAppVersion
  #define MyAppVersion "0.0.0"
#endif

[Setup]
AppId={{8C5A3F7E-2B1D-4E7A-9F3C-6A1B2C3D4E5F}
AppName=ya2ytm
AppVerName=ya2ytm {#MyAppVersion}
AppVersion={#MyAppVersion}
AppPublisher=Yereke-one
AppPublisherURL=https://github.com/Yereke-one/ya2ytm
; ставим только для текущего пользователя — права администратора не нужны
PrivilegesRequired=lowest
DefaultDirName={autopf}\ya2ytm
DisableProgramGroupPage=yes
OutputDir=..\..\installer
OutputBaseFilename=ya2ytm-windows-setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
SetupIconFile=..\icon.ico
UninstallDisplayIcon={app}\ya2ytm.exe
CloseApplications=force

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "..\..\dist\ya2ytm\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{autoprograms}\ya2ytm — перенос музыки"; Filename: "{app}\ya2ytm.exe"
Name: "{autodesktop}\ya2ytm — перенос музыки"; Filename: "{app}\ya2ytm.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\ya2ytm.exe"; Description: "{cm:LaunchProgram,ya2ytm}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{cmd}"; Parameters: "/C taskkill /IM ya2ytm.exe /F"; Flags: runhidden; RunOnceId: "KillApp"
