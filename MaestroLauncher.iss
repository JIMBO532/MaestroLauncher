; Inno Setup script for MaestroLauncher.
;
;     "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe" MaestroLauncher.iss
;
; Normally you want build.bat instead, which builds the exe first and then
; calls this with the version read out of core/__init__.py. Compiling this on
; its own works too and falls back to the version defined below.
;
; Produces launcher\MaestroLauncherSetup.exe. launcher\ is gitignored, so the
; installer lands in the same one place the exe does and neither can reach a
; commit.
;
; Installs per-user into %LOCALAPPDATA%\Programs, not Program Files, so no
; administrator rights are needed and no UAC prompt appears. That is also why
; PrivilegesRequired is lowest: with it set, Inno's {auto*} constants all
; resolve to their per-user form, so the Start Menu entry and the
; Add/Remove Programs registration go under HKCU rather than being refused.

#ifndef AppVersion
  #define AppVersion "0.1.0"
#endif

#define AppName "MaestroLauncher"
#define AppPublisher "Dimitris"
#define AppExeName "MaestroLauncher.exe"
#define ReleasesUrl "https://github.com/JIMBO532/MaestroLauncher/releases/latest"

[Setup]
; Never reuse this GUID for another program: it is the identity Windows uses
; to recognise an upgrade of this one and to find it again to uninstall it.
AppId={{6BDC25FF-3343-4B71-9AA2-691883FEFB4D}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
VersionInfoVersion={#AppVersion}

DefaultDirName={localappdata}\Programs\{#AppName}
DefaultGroupName={#AppName}
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

; The launcher's Update button runs this with /VERYSILENT /RELAUNCH=1 and
; /WAITPID1=, /WAITPID2= set to its own processes. [Code] below waits for
; them to exit and reopens the launcher afterwards -- so Restart Manager's
; own restart is off, or a successful update would start it twice.
RestartApplications=no

; On by default since Inno Setup 6.7, and inherited by everything Setup starts:
; the reopened launcher could then not follow its own folder links (error 448).
; It protects installers that run as administrator, which this one never does.
RedirectionGuard=no

; The Mojang notice goes here rather than in LicenseFile: the licence page is
; the MIT terms for this launcher's own source, which is a different thing
; from "this is not a Mojang product", and burying the second inside the
; first is how people end up never reading either.
LicenseFile=LICENSE
InfoBeforeFile=installer\disclaimer.txt

SetupIconFile=installer\MaestroLauncher.ico
; What Add/Remove Programs shows beside the entry. Pointing it at the
; installed exe rather than at a copied .ico means it cannot go stale.
UninstallDisplayIcon={app}\{#AppExeName}
UninstallDisplayName={#AppName}

OutputDir=launcher
OutputBaseFilename={#AppName}Setup
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
; Unchecked by default, which is the Windows convention: a desktop icon
; nobody asked for is the thing every installer gets complained about.
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "launcher\{#AppExeName}"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExeName}"; IconFilename: "{app}\{#AppExeName}"
Name: "{group}\Uninstall {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; IconFilename: "{app}\{#AppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(AppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent

; Nothing here removes %APPDATA%\MaestroLauncher or %APPDATA%\.minecraft on
; uninstall, and that is deliberate. The first holds a background image the
; person chose; the second is their Minecraft installation, which this
; launcher adds versions to but does not own. An uninstaller that deletes
; either would be destroying data it was never asked to manage.

[Code]
const
  SYNCHRONIZE = $00100000;
  WAIT_OBJECT_0 = 0;
  LAUNCHER_EXIT_TIMEOUT_MS = 60000;

var
  { Set only once the launcher is known to have exited. Relaunching before
    that would just hit its single-instance guard -- and if Setup dies
    before getting here, the launcher is still open to report it. }
  LauncherExited: Boolean;

function OpenProcess(dwDesiredAccess: DWORD; bInheritHandle: BOOL; dwProcessId: DWORD): THandle;
  external 'OpenProcess@kernel32.dll stdcall';
function WaitForSingleObject(hHandle: THandle; dwMilliseconds: DWORD): DWORD;
  external 'WaitForSingleObject@kernel32.dll stdcall';
function CloseHandle(hObject: THandle): BOOL;
  external 'CloseHandle@kernel32.dll stdcall';
function SetEnvironmentVariable(lpName: String; lpValue: String): BOOL;
  external 'SetEnvironmentVariableW@kernel32.dll stdcall';
function DeleteEnvironmentVariable(lpName: String; lpValue: Cardinal): BOOL;
  external 'SetEnvironmentVariableW@kernel32.dll stdcall';

function GetCurrentProcess(): THandle;
  external 'GetCurrentProcess@kernel32.dll stdcall';
function GetProcessMitigationPolicy(hProcess: THandle; Policy: Integer; var Flags: DWORD; Length: UINT_PTR): BOOL;
  external 'GetProcessMitigationPolicy@kernel32.dll stdcall';

{ True if the launcher that started this Setup was itself reopened by an
  older Setup, whose RedirectionGuard it still has. It came along to here,
  and no process can switch it off for itself. }
function RedirectionGuarded(): Boolean;
var
  Flags: DWORD;
begin
  Flags := 0;
  Result := False;
  { 16 = ProcessRedirectionTrustPolicy, bit 1 = EnforceRedirectionTrust }
  if GetProcessMitigationPolicy(GetCurrentProcess(), 16, Flags, 4) then
    Result := (Flags and 1) <> 0;
end;

{ Setup was started by the old launcher, a PyInstaller one-file build, so
  it inherited that build's private _PYI_* variables. Passed on to the
  reopened launcher they make its bootloader think it is its own child
  process, and it refuses to start: "Security validation failure: parent
  process has different executable!". Launchers up to 1.3.1 hand them over,
  so Setup has to clean them up itself. }
procedure ClearPyInstallerEnvironment();
begin
  DeleteEnvironmentVariable('_PYI_APPLICATION_HOME_DIR', 0);
  DeleteEnvironmentVariable('_PYI_ARCHIVE_FILE', 0);
  DeleteEnvironmentVariable('_PYI_PARENT_PROCESS_LEVEL', 0);
  DeleteEnvironmentVariable('_PYI_SPLASH_IPC', 0);
  SetEnvironmentVariable('PYINSTALLER_RESET_ENVIRONMENT', '1');
end;

{ True once the process is gone, including if it already was. }
function WaitForPid(const ParamName: String): Boolean;
var
  Pid: Integer;
  Handle: THandle;
begin
  Result := True;
  Pid := StrToIntDef(ExpandConstant('{param:' + ParamName + '|0}'), 0);
  if Pid <= 0 then
    Exit;
  Handle := OpenProcess(SYNCHRONIZE, False, Pid);
  if Handle = 0 then
    Exit;
  Result := WaitForSingleObject(Handle, LAUNCHER_EXIT_TIMEOUT_MS) = WAIT_OBJECT_0;
  CloseHandle(Handle);
end;

{ This code only runs in Setup's second stage (the setup.tmp it unpacks),
  which is what Smart App Control can block after the first stage has
  already started. The launcher stays open until this file appears. }
function InitializeSetup(): Boolean;
var
  ReadyFile: String;
begin
  ReadyFile := ExpandConstant('{param:READYFILE|}');
  if ReadyFile <> '' then
    SaveStringToFile(ReadyFile, 'ready', False);
  Result := True;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  LauncherExited := WaitForPid('WAITPID1') and WaitForPid('WAITPID2');
  Result := '';
end;

procedure DeinitializeSetup();
var
  ResultCode: Integer;
  Started: Boolean;
begin
  if (ExpandConstant('{param:RELAUNCH|0}') <> '1') or not LauncherExited then
    Exit;
  Started := False;
  ResultCode := 0;
  ClearPyInstallerEnvironment();
  try
    { Success or failure alike: the reopened launcher reads the marker the
      old one left and says which it was. }
    { Explorer starts the launcher as its own child, free of the policy. }
    if RedirectionGuarded() and FileExists(ExpandConstant('{app}\{#AppExeName}')) then
      Started := Exec(ExpandConstant('{win}\explorer.exe'), ExpandConstant('"{app}\{#AppExeName}"'), '',
        SW_SHOWNORMAL, ewNoWait, ResultCode);
    if not Started then
      Started := Exec(ExpandConstant('{app}\{#AppExeName}'), '', ExpandConstant('{app}'),
        SW_SHOWNORMAL, ewNoWait, ResultCode);
  except
  end;
  if Started then
    Exit;
  { Nothing else is left running to report this, so say it here. MsgBox,
    unlike SuppressibleMsgBox, shows even under /SUPPRESSMSGBOXES. }
  if MsgBox('MaestroLauncher could not be reopened after updating: ' +
      SysErrorMessage(ResultCode) + #13#10#13#10 +
      'Smart App Control or antivirus may have blocked it. ' +
      'Open the release page to download it yourself?',
      mbError, MB_YESNO) = IDYES then
    ShellExec('open', '{#ReleasesUrl}', '', '', SW_SHOWNORMAL, ewNoWait, ResultCode);
end;
