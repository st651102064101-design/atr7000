; Inno Setup script: builds ATR7000Bridge-Setup-<version>.exe from the PyInstaller output.
; Built by .github/workflows/build-windows.yml (or locally: ISCC.exe /DAppVersion=1.0.0 ATR7000Bridge.iss)

#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif

[Setup]
AppName=ATR7000 Bridge
AppVersion={#AppVersion}
AppPublisher=ABSS
DefaultDirName={localappdata}\ATR7000Bridge
DefaultGroupName=ATR7000 Bridge
; per-user install: no admin needed, and the bridge can write its settings next to the .exe
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=ATR7000Bridge-Setup-{#AppVersion}
Compression=lzma
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\ATR7000Bridge.exe

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Files]
Source: "..\dist\ATR7000Bridge.exe"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\ATR7000 Bridge"; Filename: "{app}\ATR7000Bridge.exe"; WorkingDir: "{app}"
Name: "{autodesktop}\ATR7000 Bridge"; Filename: "{app}\ATR7000Bridge.exe"; WorkingDir: "{app}"

[Run]
Filename: "{app}\ATR7000Bridge.exe"; WorkingDir: "{app}"; Description: "เปิด ATR7000 Bridge"; Flags: postinstall nowait skipifsilent
