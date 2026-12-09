; Inno Setup script for TheDeskBoard-Setup.exe - built by .github/workflows/build-app.yml
; Installs for the current user only (no admin password), so the app can keep its settings and logs
; in its own folder, exactly like the zip version does.
#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

[Setup]
AppId={{7C1E6F2A-4B8D-4E1F-9A51-3D2B8C6E0F47}
AppName=The DeskBoard
AppVersion={#AppVersion}
AppVerName=The DeskBoard {#AppVersion}
AppPublisher=Mohamed Azri
AppPublisherURL=https://github.com/MohamedAzri20/the-deskboard
AppSupportURL=https://github.com/MohamedAzri20/the-deskboard/issues
DefaultDirName={localappdata}\Programs\TheDeskBoard
PrivilegesRequired=lowest
DisableProgramGroupPage=yes
LicenseFile=..\LICENSE
OutputDir=..\dist-installer
OutputBaseFilename=TheDeskBoard-Setup
SetupIconFile=..\build\icon.ico
UninstallDisplayIcon={app}\TheDeskBoard.exe
UninstallDisplayName=The DeskBoard
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
; the running app is closed before its files are replaced (updates run this installer silently)
CloseApplications=force
RestartApplications=no

[Tasks]
Name: "desktopicon"; Description: "Create a desktop icon"
Name: "autostart"; Description: "Start The DeskBoard when I sign in to Windows (recommended)"

[Files]
Source: "..\dist\TheDeskBoard\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion
Source: "..\dashboard.html"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\sw.js"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\icon-192.png"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\icon-512.png"; DestDir: "{app}"; Flags: ignoreversion
; the phone app - offered when a phone is plugged in
Source: "..\TheDeskBoard.apk"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\TheDeskBoard-apk.txt"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\README.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\LICENSE"; DestDir: "{app}"; Flags: ignoreversion

[Messages]
FinishedLabel=The DeskBoard is installed.%n%nNext: plug your Android phone into this laptop with a USB data cable (USB debugging on, unlock the phone). The DeskBoard asks whether to use it, then installs the phone app on it.
FinishedLabelNoIcons=The DeskBoard is installed.%n%nNext: plug your Android phone into this laptop with a USB data cable (USB debugging on, unlock the phone). The DeskBoard asks whether to use it, then installs the phone app on it.

[Icons]
Name: "{autoprograms}\The DeskBoard"; Filename: "{app}\TheDeskBoard.exe"
Name: "{autodesktop}\The DeskBoard"; Filename: "{app}\TheDeskBoard.exe"; Tasks: desktopicon

[Registry]
; same entry the tray icon's "Start with Windows" switches on and off
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "TheDeskBoard"; ValueData: """{app}\TheDeskBoard.exe"" --autostart"; Tasks: autostart

[Run]
; no skipifsilent: after a silent update the new version starts again by itself
Filename: "{app}\TheDeskBoard.exe"; Description: "Start The DeskBoard now"; Flags: nowait postinstall

[UninstallRun]
Filename: "{cmd}"; Parameters: "/C taskkill /F /IM TheDeskBoard.exe"; Flags: runhidden; RunOnceId: "StopApp"
Filename: "{app}\platform-tools\adb.exe"; Parameters: "kill-server"; Flags: runhidden skipifdoesntexist; RunOnceId: "StopAdb"

[Code]
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usPostUninstall then
  begin
    RegDeleteValue(HKEY_CURRENT_USER, 'Software\Microsoft\Windows\CurrentVersion\Run', 'TheDeskBoard');
    if (not UninstallSilent()) and DirExists(ExpandConstant('{app}')) then
      if MsgBox('Also delete your DeskBoard settings, key, logs and downloaded Android tools?'#13#10#13#10 +
                'Choose No to keep them for a later reinstall.', mbConfirmation, MB_YESNO) = IDYES then
        DelTree(ExpandConstant('{app}'), True, True, True);
  end;
end;
