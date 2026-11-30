<#
.SYNOPSIS
  Point the AWS CLI, boto3, and the CDK at this project's own credentials file.

.DESCRIPTION
  Learner Lab credentials are stored in Lockmaxxing\.aws\credentials (gitignored)
  instead of %USERPROFILE%\.aws\credentials. This script sets, for the current
  PowerShell window only:
    AWS_SHARED_CREDENTIALS_FILE = Lockmaxxing\.aws\credentials
    AWS_CONFIG_FILE             = Lockmaxxing\.aws\config   (region us-east-1)

  Dot-source it (note the leading ". ") so the variables stay in your terminal:
    . .\tools\lab_env.ps1          # use project credentials in this window
    . .\tools\lab_env.ps1 -Edit    # open the credentials file in Notepad to paste new ones

  bootstrap.ps1, deploy.ps1 and deploy_fallback.ps1 load it automatically.
#>
[CmdletBinding()]
param(
    [switch]$Edit
)

& {
    param($ProjectRoot, $OpenEditor)

    $awsDir = Join-Path $ProjectRoot ".aws"
    $credFile = Join-Path $awsDir "credentials"
    $configFile = Join-Path $awsDir "config"

    if (-not (Test-Path $awsDir)) {
        New-Item -ItemType Directory -Path $awsDir | Out-Null
    }
    if (-not (Test-Path $configFile)) {
        Set-Content -Path $configFile -Encoding ASCII -Value "[default]`r`nregion = us-east-1`r`noutput = json"
    }

    # Process-wide for this terminal; does not touch %USERPROFILE%\.aws.
    $env:AWS_SHARED_CREDENTIALS_FILE = $credFile
    $env:AWS_CONFIG_FILE = $configFile

    if ($OpenEditor) {
        # Create the file first, otherwise Notepad may save it as credentials.txt.
        if (-not (Test-Path $credFile)) { New-Item -ItemType File -Path $credFile | Out-Null }
        Write-Host "Paste the [default] block from Learner Lab 'AWS Details > AWS CLI', save, and close Notepad." -ForegroundColor Cyan
        Start-Process notepad.exe -ArgumentList "`"$credFile`"" -Wait
    }

    if (-not (Test-Path $credFile) -or (Get-Item $credFile).Length -eq 0) {
        Write-Warning "No credentials yet in $credFile. Run: . .\tools\lab_env.ps1 -Edit"
    } else {
        Write-Host "Using project AWS credentials: $credFile" -ForegroundColor DarkGray
    }
} (Split-Path -Parent $PSScriptRoot) $Edit.IsPresent
