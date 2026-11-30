; Build using Inno Setup 7 (6.4+ is also supported).
#ifndef AppVersion
  #define AppVersion "1.3.4"
#endif
#define ProjectRoot SourcePath + ".."
#ifndef PayloadDir
  #define PayloadDir ProjectRoot + "\dist\AnimeVault"
#endif
#define VaultAppId "BB4AB6A4-91CC-4BBF-B367-BC22D14E8C37"

[Setup]
AppId={{{#VaultAppId}}
AppName=Anime Vault
AppVersion={#AppVersion}
VersionInfoVersion={#AppVersion}
AppPublisher=Agent47c
AppPublisherURL=https://github.com/Agent47c/Anime-Vault
AppSupportURL=https://github.com/Agent47c/Anime-Vault/issues
AppUpdatesURL=https://github.com/Agent47c/Anime-Vault
DefaultDirName=C:\Program Files\Anime Vault
UsePreviousAppDir=yes
DisableDirPage=no
DefaultGroupName=Anime Vault
DisableProgramGroupPage=yes
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.17763
OutputDir={#ProjectRoot}\dist\installer
OutputBaseFilename=AnimeVault-Setup-{#AppVersion}-windows-x64
SetupIconFile={#ProjectRoot}\assets\app.ico
UninstallDisplayIcon={app}\_internal\assets\app.ico
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
WizardSizePercent=110
WizardSmallImageFile=artwork\wizard-icon.png
WizardImageFile=artwork\wizard-panel.png
AppMutex=Global\AnimeVault.Installed.Desktop,AnimeVault.Installed.Desktop
CloseApplications=yes
CloseApplicationsFilter=*.exe,*.dll,*.pyd
RestartApplications=no
AlwaysRestart=no
SetupLogging=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts:"; Flags: unchecked

[Files]
Source: "{#PayloadDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#ProjectRoot}\docs\INSTALLER_GUIDE.md"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\Anime Vault"; Filename: "{app}\AnimeVault.exe"; WorkingDir: "{app}"; IconFilename: "{app}\_internal\assets\app.ico"; AppUserModelID: "AnimeVault.Desktop.MediaManager"
Name: "{autodesktop}\Anime Vault"; Filename: "{app}\AnimeVault.exe"; WorkingDir: "{app}"; IconFilename: "{app}\_internal\assets\app.ico"; AppUserModelID: "AnimeVault.Desktop.MediaManager"; Tasks: desktopicon

[Run]
Filename: "{app}\AnimeVault.exe"; Description: "Launch Anime Vault"; Flags: nowait postinstall skipifsilent unchecked runasoriginaluser

[Code]
const
  UninstallKey = 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{{#VaultAppId}}_is1';

var
  ExistingDirectory: String;

function OpenFileForWrite(FileName: String; DesiredAccess, ShareMode: Cardinal;
  SecurityAttributes: Integer; CreationDisposition, Flags: Cardinal;
  Template: THandle): THandle;
  external 'CreateFileW@kernel32.dll stdcall';
function CloseFileHandle(Handle: THandle): Boolean;
  external 'CloseHandle@kernel32.dll stdcall';

function ReplacementError(const FileName: String): String;
var
  Handle: THandle;
  ErrorCode: Integer;
begin
  Result := '';

  { Request write access without writing or truncating the installed file.
    Windows rejects this request while the file is mapped into a process. }
  Handle := OpenFileForWrite(FileName, $0002, $0007, 0, 3, $0080, 0);
  if Handle <> THandle(-1) then begin
    CloseFileHandle(Handle);
    exit;
  end;

  ErrorCode := DLLGetLastError;
  if (ErrorCode = 2) or (ErrorCode = 3) then exit;
  Log('Cannot replace ' + FileName + '. Windows error ' + IntToStr(ErrorCode) + '.');
  Result :=
    'Setup cannot replace ' + ExtractFileName(FileName) + ' (Windows error ' + IntToStr(ErrorCode) + ').' + #13#10#13#10 +
    'Open Anime Vault from the system tray and choose Exit completely.' + #13#10 +
    'If the previous version is connected to Chrome, temporarily turn off the Anime Vault extension in chrome://extensions, then retry Setup.';
end;

function ContainsAnimeVault(Directory: String): Boolean;
begin
  Result := (Directory <> '') and
    FileExists(AddBackslash(Directory) + 'AnimeVault.exe') and
    FileExists(AddBackslash(Directory) + '_internal\assets\app.ico');
end;

function RegisteredDirectory(RootKey: Integer): String;
var
  Directory: String;
begin
  Result := '';
  if RegQueryStringValue(RootKey, UninstallKey, 'Inno Setup: App Path', Directory) and
     ContainsAnimeVault(Directory) then
    Result := Directory
  else if RegQueryStringValue(RootKey, UninstallKey, 'InstallLocation', Directory) and
          ContainsAnimeVault(Directory) then
    Result := Directory;
end;

procedure InitializeWizard;
begin
  ExistingDirectory := RegisteredDirectory(HKLM64);
  if ExistingDirectory = '' then ExistingDirectory := RegisteredDirectory(HKLM32);
  if ExistingDirectory = '' then ExistingDirectory := RegisteredDirectory(HKCU);
  if (ExistingDirectory = '') and ContainsAnimeVault(WizardDirValue) then
    ExistingDirectory := WizardDirValue;

  if ExistingDirectory <> '' then
    WizardForm.DirEdit.Text := ExistingDirectory;
end;

function ShouldSkipPage(PageID: Integer): Boolean;
begin
  Result := (PageID = wpSelectDir) and (ExistingDirectory <> '');
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Directory: String;
begin
  Result := '';
  if (ExistingDirectory <> '') and
     (CompareText(RemoveBackslashUnlessRoot(WizardDirValue), RemoveBackslashUnlessRoot(ExistingDirectory)) <> 0) then begin
    Result := 'Update Anime Vault in its existing installation folder: ' + ExistingDirectory;
    exit;
  end;

  Directory := AddBackslash(WizardDirValue);
  Result := ReplacementError(Directory + 'AnimeVault.exe');
  if Result = '' then Result := ReplacementError(Directory + '_internal\PyQt5\QtCore.pyd');
  if Result = '' then Result := ReplacementError(Directory + '_internal\PyQt5\Qt5\bin\Qt5Core.dll');
  if Result = '' then Result := ReplacementError(Directory + 'engine\AnimeVaultTorrentHost.exe');
end;

procedure CurPageChanged(CurPageID: Integer);
begin
  if (CurPageID = wpReady) and ContainsAnimeVault(WizardDirValue) then
    WizardForm.ReadyLabel.Caption := 'Setup is ready to update the existing Anime Vault installation.'
  else if CurPageID = wpReady then
    WizardForm.ReadyLabel.Caption := 'Setup is ready to install Anime Vault.';
end;
