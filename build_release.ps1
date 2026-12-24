param(
    [string]$Version = "v1.9.0-beta.2",
    [string]$PythonExecutable = "python",
    [string]$ReleaseDirectory = "release",
    [switch]$SkipDependencyInstall,
    [switch]$DisableGearTab
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$AppName = "EAB"
$DisplayName = "Epic7 Assist Bot"
$ReleaseRoot = [System.IO.Path]::GetFullPath((Join-Path $ProjectRoot $ReleaseDirectory))
$BuildRoot = Join-Path $ProjectRoot "build/release-work"
$DistRoot = Join-Path $BuildRoot "dist"
if (-not (Test-Path -LiteralPath (Join-Path $ProjectRoot "gear_private/check_release.py"))) {
    throw "The private release checker is required."
}
if ($env:EAB_APPROVAL_PUBLIC_HEX -and $env:EAB_APPROVAL_PUBLIC_HEX -notmatch '^[0-9a-fA-F]{64}$') {
    throw "Invalid EAB_APPROVAL_PUBLIC_HEX format."
}
$NormalizedVersion = if ($Version.StartsWith("v")) { $Version } else { "v$Version" }
$NumericVersion = if ($NormalizedVersion.StartsWith("v")) { $NormalizedVersion.Substring(1) } else { $NormalizedVersion }
$CoreVersion = ($NumericVersion -split '-', 2)[0]
$CoreParts = @($CoreVersion.Split('.') | ForEach-Object { [int]$_ })
while ($CoreParts.Count -lt 3) { $CoreParts += 0 }
$PreReleaseBuild = 0
if ($NumericVersion -match '-(?:alpha|beta|rc)[.-]?(\d+)$') {
    $PreReleaseBuild = [int]$Matches[1]
}
$FileVersionTuple = "$($CoreParts[0]), $($CoreParts[1]), $($CoreParts[2]), $PreReleaseBuild"
if ($NormalizedVersion -notmatch '^v\d+\.\d+\.\d+(-(alpha|beta|rc)[.-]?\d+)?$') {
    throw "Invalid release version: $Version"
}
foreach ($PackagePrefix in @("EAB")) {
    foreach ($Suffix in @(".zip", ".zip.sha256.txt")) {
        $ExistingArtifact = Join-Path $ReleaseRoot "$PackagePrefix-$NormalizedVersion$Suffix"
        if (Test-Path -LiteralPath $ExistingArtifact) {
            throw "Release artifact already exists; choose another output folder: $ExistingArtifact"
        }
    }
}

Set-Location $ProjectRoot

Write-Host "== $DisplayName (EAB) release build =="
Write-Host "Version: $NormalizedVersion"
Write-Host ""

if (-not (Test-Path "main.py")) {
    throw "main.py was not found. Run this script from the project root."
}

Write-Host "Checking Python..."
& $PythonExecutable --version

if (-not $SkipDependencyInstall) {
    Write-Host "Installing Python dependencies..."
    & $PythonExecutable -m pip install -r requirements.txt pyinstaller
    if ($LASTEXITCODE -ne 0) { throw "Dependency installation failed." }
}

Write-Host "Checking executable icon..."
$IconPath = Join-Path $ProjectRoot "assets\icons\app_icon_multi_size.ico"
if (-not (Test-Path $IconPath)) {
    throw "Executable icon was not found: $IconPath"
}

New-Item -ItemType Directory -Path $BuildRoot -Force | Out-Null
$VersionFile = Join-Path $BuildRoot "file_version_info.txt"
Write-Host "Generating Windows version metadata..."
@"
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers=($FileVersionTuple),
    prodvers=($FileVersionTuple),
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable(
        u'040904B0',
        [
          StringStruct(u'CompanyName', u'pelierze'),
          StringStruct(u'FileDescription', u'$DisplayName (EAB)'),
          StringStruct(u'FileVersion', u'$NumericVersion'),
          StringStruct(u'InternalName', u'EAB'),
          StringStruct(u'OriginalFilename', u'EAB.exe'),
          StringStruct(u'ProductName', u'$DisplayName'),
          StringStruct(u'ProductVersion', u'$NumericVersion'),
        ]
      )
    ]),
    VarFileInfo([VarStruct(u'Translation', [1033, 1200])])
  ]
)
"@ | Set-Content -Path $VersionFile -Encoding ASCII

New-Item -ItemType Directory -Path $ReleaseRoot -Force | Out-Null

Write-Host "Building Windows app with PyInstaller..."
$PreviousVersionFile = $env:EAB_VERSION_FILE
$PreviousDisableGearTab = $env:EAB_DISABLE_GEAR_TAB
try {
    $env:EAB_DISABLE_GEAR_TAB = if ($DisableGearTab) { "1" } else { "0" }
    $env:EAB_VERSION_FILE = $VersionFile
    & $PythonExecutable -m PyInstaller `
    --noconfirm `
    --clean `
    --distpath $DistRoot `
    --workpath $BuildRoot `
    EAB.spec
} finally {
    $env:EAB_VERSION_FILE = $PreviousVersionFile
    $env:EAB_DISABLE_GEAR_TAB = $PreviousDisableGearTab
}
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller build failed."
}

$BuiltDir = Join-Path $DistRoot $AppName
if (-not (Test-Path $BuiltDir)) {
    throw "Build failed: $BuiltDir was not created."
}
if (-not (Test-Path (Join-Path $BuiltDir "EAB-Updater.exe"))) {
    throw "Automatic updater executable is missing from the build."
}

# Update the certifi pin in requirements.txt to refresh the bundled trust roots.
Write-Host "Checking the packaged CA bundle..."
& $PythonExecutable -c @"
import certifi, pathlib, ssl, sys
root = pathlib.Path(sys.argv[1]) / '_internal'
pem = root / 'certifi' / 'cacert.pem'
pin = 'certifi==' + certifi.__version__
if pin not in pathlib.Path('requirements.txt').read_text(encoding='utf-8').splitlines():
    sys.exit('Installed certifi differs from requirements.txt')
if pem.read_bytes() != pathlib.Path(certifi.where()).read_bytes() or not ssl.create_default_context(cafile=str(pem)).get_ca_certs():
    sys.exit('Missing or invalid packaged CA bundle')
if not list(root.glob('certifi-*.dist-info/licenses/LICENSE*')):
    sys.exit('Missing certifi license')
print(pin)
"@ $BuiltDir
if ($LASTEXITCODE -ne 0) { throw "CA bundle validation failed." }

Write-Host "Validating and creating EAB release package..."
$GearOptions = @()
if ($DisableGearTab) { $GearOptions += "--disable-gear-tab" }
& $PythonExecutable -m gear_private.check_release $BuiltDir (Join-Path $BuildRoot "EAB/COLLECT-00.toc") --output $ReleaseRoot --version $NormalizedVersion @GearOptions
if ($LASTEXITCODE -ne 0) {
    throw "Release package generation failed."
}

Write-Host ""
Write-Host "Checked candidate ready. Publishing requires separate approval."
