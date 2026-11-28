[Setup]
AppId={{8F3A21C0-5E4B-4D19-9A2E-7B6C1D0E4F10}
AppName=OmniSound Ultra
AppVersion=1.0
AppPublisher=OmniSound
DefaultDirName={localappdata}\OmniSoundUltra
DefaultGroupName=OmniSound Ultra
PrivilegesRequired=lowest
DisableDirPage=no
DisableProgramGroupPage=yes
OutputDir=C:\omnisound_ultra\installer_out
OutputBaseFilename=OmniSoundUltra_v1.0_Setup
SetupIconFile=C:\omnisound_ultra\icon.ico
UninstallDisplayIcon={app}\OmniSoundUltra_v1.0.exe
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"

[Tasks]
Name: "desktopicon"; Description: "Создать ярлык на рабочем столе"; GroupDescription: "Дополнительные значки:"

[Files]
Source: "C:\omnisound_ultra\dist\OmniSoundUltra_v1.0.exe"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\OmniSound Ultra"; Filename: "{app}\OmniSoundUltra_v1.0.exe"; WorkingDir: "{app}"
Name: "{autodesktop}\OmniSound Ultra"; Filename: "{app}\OmniSoundUltra_v1.0.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\OmniSoundUltra_v1.0.exe"; Description: "Запустить OmniSound Ultra"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{app}\webview_cache"
Type: files; Name: "{app}\error.log"