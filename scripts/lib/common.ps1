# Shared helpers for scripts/ybm.ps1 and the internal run_*.ps1 launchers.
# Not a user-facing entry point - dot-source this, don't run it directly.

$Script:YbmRoot = (Resolve-Path "$PSScriptRoot\..\..").Path
$Script:YbmVenvPython = Join-Path $Script:YbmRoot "backend\.venv\Scripts\python.exe"

# Pinned on purpose. An unpinned https://astral.sh/uv/install.ps1 means two
# machines a week apart get different uv versions, and a bad uv release breaks
# every YBM install at once with nothing changed on our side.
$Script:YbmUvVersion = "0.9.7"

function Resolve-YbmUv {
  # Resolved to an absolute path rather than trusting PATH: a PATH entry
  # written by a child process is invisible to the process that spawned it,
  # so a freshly installed uv is findable by location before it is findable
  # by name.
  foreach ($candidate in @(
    $env:YBM_UV_PATH,
    (Join-Path $HOME ".local\bin\uv.exe"),
    (Join-Path $env:LOCALAPPDATA "Programs\uv\uv.exe")
  )) {
    if ($candidate -and (Test-Path -LiteralPath $candidate)) { return $candidate }
  }
  $onPath = Get-Command uv -ErrorAction SilentlyContinue
  if ($onPath) { return $onPath.Source }
  return $null
}

function Install-YbmUv {
  <#
    Returns a usable uv path, installing uv first when it is missing.

    This is the whole reason YBM.bat can be the only file a person ever
    double-clicks. Setup used to throw "uv is not installed, install it then
    re-run", which meant a second, different entry point (YBM-Setup.cmd) had
    to exist purely to run the installer that did this one step.

    uv is the only thing YBM bootstraps: it is a standalone binary needing no
    Python, and `uv sync` then provides the interpreter itself.
  #>
  $uv = Resolve-YbmUv
  if ($uv) { return $uv }

  $installer = "https://astral.sh/uv/$Script:YbmUvVersion/install.ps1"
  Write-Host "Installing uv $Script:YbmUvVersion (standalone; no Python needed)..." -ForegroundColor Cyan
  $installerFile = Join-Path ([IO.Path]::GetTempPath()) "ybm-uv-$Script:YbmUvVersion.ps1"
  try {
    Save-InstallDownload -Url $installer -Destination $installerFile -Label "uv download"
    # Captured, not left in the pipeline: anything this function emits becomes
    # part of its return value, so the installer's console chatter used to be
    # returned together with the path ("& $uv sync" then failed with 'The term
    # "Downloading uv ... everything's installed!" is not recognized'). It is
    # also noise - "restart your shell to update PATH" means nothing to someone
    # who only wanted YBM to start - so it is shown only when the install fails.
    $installerOutput = @(& powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File $installerFile 2>&1 | ForEach-Object { "$_" })
    if ($LASTEXITCODE -ne 0) { throw "uv installer exited with code $LASTEXITCODE. $($installerOutput -join ' ')" }
  } catch {
    throw "Could not install uv from $installer ($($_.Exception.Message)). Check your internet connection and try again - uv is the only thing YBM needs to bootstrap."
  } finally {
    Remove-Item -LiteralPath $installerFile -Force -ErrorAction SilentlyContinue
  }

  $uv = Resolve-YbmUv
  if (-not $uv) {
    throw "uv installed but could not be located. Looked in ~\.local\bin and %LOCALAPPDATA%\Programs\uv. Set YBM_UV_PATH and try again."
  }
  Write-Host "uv at $uv" -ForegroundColor Green
  return [string]$uv
}

function Get-YbmPython {
  if (Test-Path -LiteralPath $Script:YbmVenvPython) {
    return $Script:YbmVenvPython
  }
  Write-Warning "backend\.venv not found - falling back to 'python' on PATH. Run '.\scripts\ybm.ps1 setup' first."
  return "python"
}

function Get-YbmPythonW {
  # Windowless variant (no console flash) - for the tray app specifically,
  # which is meant to run detached from a shortcut, not a terminal.
  $pythonw = Join-Path (Split-Path $Script:YbmVenvPython -Parent) "pythonw.exe"
  if (Test-Path -LiteralPath $pythonw) {
    return $pythonw
  }
  Write-Warning "backend\.venv\Scripts\pythonw.exe not found - falling back to 'pythonw' on PATH. Run '.\scripts\ybm.ps1 setup' first."
  return "pythonw"
}

function Import-DotEnv {
  param([string]$Path = (Join-Path $Script:YbmRoot ".env"))
  if (-not (Test-Path -LiteralPath $Path)) {
    return
  }
  foreach ($line in Get-Content -LiteralPath $Path) {
    $trimmed = $line.Trim()
    if (-not $trimmed -or $trimmed.StartsWith("#") -or -not $trimmed.Contains("=")) {
      continue
    }
    $parts = $trimmed.Split("=", 2)
    $key = $parts[0].Trim()
    $value = $parts[1].Trim().Trim('"')
    if (-not (Test-Path "Env:$key")) {
      Set-Item -Path "Env:$key" -Value $value
    }
  }
}
