; Inno Setup 6 installer script for PrismDesk (Windows x64, per-user, zero admin required)
; Compile via:
;   ISCC.exe /DMyAppVersion=0.4.1 /DSourceDir=..\dist\PrismDesk-Windows-x64 /DOutputDir=..\dist installer\prismdesk.iss

#ifndef MyAppVersion
  #define MyAppVersion "0.4.1"
#endif
#ifndef SourceDir
  #define SourceDir "..\dist\PrismDesk-Windows-x64"
#endif
#ifndef OutputDir
  #define OutputDir "..\dist"
#endif

#define MyAppName "PrismDesk"
#define MyAppPublisher "DFrostIce"
#define MyAppURL "https://github.com/DFrostIce/PrismDesk"

[Setup]
AppId={{8D6E3E4B-9C4A-4B53-B39B-5F5A41D9F012}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases
DefaultDirName={localappdata}\Programs\PrismDesk
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
LicenseFile=..\LICENSE
OutputDir={#OutputDir}
OutputBaseFilename=PrismDesk-v{#MyAppVersion}-Setup-x64
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern
ChangesEnvironment=yes
UninstallDisplayName={#MyAppName} {#MyAppVersion}

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "addtopath"; Description: "Add PrismDesk to your User PATH (recommended)"; GroupDescription: "Additional options:"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\PrismDesk Doctor (Check Setup & MCP Config)"; Filename: "{app}\prismdesk-doctor.cmd"
Name: "{group}\Uninstall PrismDesk"; Filename: "{uninstallexe}"

[Run]
Filename: "{app}\prismdesk-doctor.cmd"; Description: "Run PrismDesk Doctor to verify setup and copy MCP config"; Flags: postinstall shellexec skipifsilent

[UninstallRun]
Filename: "{app}\runtime\python.exe"; Parameters: "-m prismdesk.cli uninstall-child-autostart"; Flags: runhidden; RunOnceId: "PrismDeskRemoveChildAutostart"

[Code]
const
  EnvKey = 'Environment';

function NormalizePathPart(const S: string): string;
begin
  Result := Trim(S);
  while (Length(Result) > 1) and (Result[Length(Result)] = '\') do
    Delete(Result, Length(Result), 1);
end;

procedure AddDirToUserPath(const DirPath: string);
var
  OrigPath, Target, Remaining, Part: string;
  P: Integer;
begin
  Target := NormalizePathPart(DirPath);
  if Target = '' then Exit;

  if not RegQueryStringValue(HKEY_CURRENT_USER, EnvKey, 'Path', OrigPath) then
    OrigPath := '';

  Remaining := OrigPath;
  while Remaining <> '' do
  begin
    P := Pos(';', Remaining);
    if P > 0 then
    begin
      Part := Copy(Remaining, 1, P - 1);
      Delete(Remaining, 1, P);
    end
    else
    begin
      Part := Remaining;
      Remaining := '';
    end;
    if CompareText(NormalizePathPart(Part), Target) = 0 then
      Exit; // Already present
  end;

  if (OrigPath <> '') and (OrigPath[Length(OrigPath)] <> ';') then
    OrigPath := OrigPath + ';';
  RegWriteExpandStringValue(HKEY_CURRENT_USER, EnvKey, 'Path', OrigPath + Target);
end;

procedure RemoveDirFromUserPath(const DirPath: string);
var
  OrigPath, Target, Remaining, Part, NewPath: string;
  P: Integer;
begin
  Target := NormalizePathPart(DirPath);
  if Target = '' then Exit;
  if not RegQueryStringValue(HKEY_CURRENT_USER, EnvKey, 'Path', OrigPath) then
    Exit;

  NewPath := '';
  Remaining := OrigPath;
  while Remaining <> '' do
  begin
    P := Pos(';', Remaining);
    if P > 0 then
    begin
      Part := Copy(Remaining, 1, P - 1);
      Delete(Remaining, 1, P);
    end
    else
    begin
      Part := Remaining;
      Remaining := '';
    end;
    if (Trim(Part) <> '') and (CompareText(NormalizePathPart(Part), Target) <> 0) then
    begin
      if NewPath <> '' then
        NewPath := NewPath + ';';
      NewPath := NewPath + Part;
    end;
  end;

  RegWriteExpandStringValue(HKEY_CURRENT_USER, EnvKey, 'Path', NewPath);
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if (CurStep = ssPostInstall) and WizardIsTaskSelected('addtopath') then
    AddDirToUserPath(ExpandConstant('{app}'));
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usPostUninstall then
    RemoveDirFromUserPath(ExpandConstant('{app}'));
end;
