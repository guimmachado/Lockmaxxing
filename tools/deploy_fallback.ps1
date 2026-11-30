<#
.SYNOPSIS
  No-bootstrap fallback deploy (only if tools/bootstrap.ps1 is blocked in your lab).

.DESCRIPTION
  1. Creates a plain S3 bucket lockmaxxing-assets-<account>-<region> (if missing)
  2. cdk synth with -c lab:assetsBucket=<bucket>
  3. Uploads the file assets with tools/publish_assets.py
  4. Deploys the synthesized template with "aws cloudformation deploy"
  5. Invokes the hello Lambda

.EXAMPLE
  .\tools\deploy_fallback.ps1
#>
[CmdletBinding()]
param(
    [string]$Region = "us-east-1",
    [string]$AwsProfile = "",
    [string]$StackName = "LockmaxxingHello"
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$infra = Join-Path $root "infra"
$venvScripts = Join-Path $root ".venv\Scripts"

# Use the project's own credentials file (Lockmaxxing\.aws\credentials).
. (Join-Path $PSScriptRoot "lab_env.ps1")

if (-not (Test-Path (Join-Path $venvScripts "python.exe"))) { throw "Missing .venv. See README 'Setup'." }
$env:VIRTUAL_ENV = Join-Path $root ".venv"
$env:PATH = "$venvScripts;$env:PATH"
if (-not (Get-Command npx -ErrorAction SilentlyContinue)) { throw "Node.js (npx) not found. Install Node.js LTS." }

$env:AWS_REGION = $Region
$env:AWS_DEFAULT_REGION = $Region
$profileArgs = @()
$pyProfileArgs = @()
if ($AwsProfile) { $profileArgs = @("--profile", $AwsProfile); $pyProfileArgs = @("--profile", $AwsProfile) }

$account = aws sts get-caller-identity --query Account --output text @profileArgs
if ($LASTEXITCODE -ne 0 -or -not $account) { throw "No valid AWS credentials. Refresh them from 'AWS Details'." }
$bucket = "lockmaxxing-assets-$account-$Region"
Write-Host "Account: $account  Region: $Region  Asset bucket: $bucket" -ForegroundColor Cyan

# 1. Asset bucket (head-bucket writes to stderr when missing, so don't stop on it)
$ErrorActionPreference = "Continue"
aws s3api head-bucket --bucket $bucket @profileArgs 2>$null | Out-Null
$exists = ($LASTEXITCODE -eq 0)
$ErrorActionPreference = "Stop"
if (-not $exists) {
    Write-Host "Creating bucket $bucket..." -ForegroundColor Cyan
    if ($Region -eq "us-east-1") {
        aws s3api create-bucket --bucket $bucket @profileArgs | Out-Null
    } else {
        aws s3api create-bucket --bucket $bucket --create-bucket-configuration "LocationConstraint=$Region" @profileArgs | Out-Null
    }
    if ($LASTEXITCODE -ne 0) { throw "Could not create $bucket" }
    aws s3api put-public-access-block --bucket $bucket @profileArgs `
        --public-access-block-configuration "BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true"
}

Push-Location $infra
try {
    if (-not (Test-Path "node_modules\aws-cdk")) {
        if (Test-Path "package-lock.json") { npm ci } else { npm install }
        if ($LASTEXITCODE -ne 0) { throw "npm install failed" }
    }

    # 2. Synth against the fallback bucket
    npx cdk synth $StackName --quiet -c "lab:assetsBucket=$bucket" @profileArgs
    if ($LASTEXITCODE -ne 0) { throw "cdk synth failed" }
}
finally {
    Pop-Location
}

# 3. Upload assets
python (Join-Path $PSScriptRoot "publish_assets.py") --assembly (Join-Path $infra "cdk.out") --stack $StackName --region $Region @pyProfileArgs
if ($LASTEXITCODE -ne 0) { throw "Asset upload failed" }

# 4. Deploy the template directly with CloudFormation
aws cloudformation deploy `
    --stack-name $StackName `
    --template-file (Join-Path $infra "cdk.out\$StackName.template.json") `
    --s3-bucket $bucket --s3-prefix templates `
    --tags "project=lockmaxxing" `
    --no-fail-on-empty-changeset @profileArgs
if ($LASTEXITCODE -ne 0) { throw "CloudFormation deploy failed. See: aws cloudformation describe-stack-events --stack-name $StackName" }

# 5. Smoke test
$functionName = aws cloudformation describe-stacks --stack-name $StackName @profileArgs `
    --query "Stacks[0].Outputs[?OutputKey=='HelloFunctionName'].OutputValue" --output text
$outFile = Join-Path $env:TEMP "lockmaxxing-hello-response.json"
aws lambda invoke --function-name $functionName $outFile @profileArgs | Out-Null
if ($LASTEXITCODE -ne 0) { throw "Lambda invoke failed" }
Get-Content $outFile -Raw | Write-Host
Remove-Item $outFile -ErrorAction SilentlyContinue
Write-Host "Fallback deploy complete." -ForegroundColor Green
