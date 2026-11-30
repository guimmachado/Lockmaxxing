<#
.SYNOPSIS
  Role-free CDK bootstrap for AWS Academy Learner Lab.

.DESCRIPTION
  Deploys infra/bootstrap/lab-bootstrap.yaml as the "LockmaxxingBootstrap" stack.
  It creates only the CDK asset staging bucket and the bootstrap version SSM
  parameter (no IAM roles). Run it once per lab account; re-running is safe.

  Requires active Learner Lab credentials (AWS Details > AWS CLI) in
  ~/.aws/credentials.

.EXAMPLE
  .\tools\bootstrap.ps1
  .\tools\bootstrap.ps1 -Region us-east-1 -Qualifier lockmaxx
#>
[CmdletBinding()]
param(
    [string]$Region = "us-east-1",
    [string]$Qualifier = "lockmaxx",
    [string]$StackName = "LockmaxxingBootstrap",
    [string]$AwsProfile = ""
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$template = Join-Path $root "infra\bootstrap\lab-bootstrap.yaml"

# Use the project's own credentials file (Lockmaxxing\.aws\credentials).
. (Join-Path $PSScriptRoot "lab_env.ps1")

$profileArgs = @()
if ($AwsProfile) { $profileArgs = @("--profile", $AwsProfile) }

Write-Host "Checking AWS credentials..." -ForegroundColor Cyan
$account = aws sts get-caller-identity --query Account --output text --region $Region @profileArgs
if ($LASTEXITCODE -ne 0 -or -not $account) {
    throw "No valid AWS credentials. Start the lab and copy 'AWS Details > AWS CLI' into ~/.aws/credentials."
}
Write-Host "Account: $account  Region: $Region  Qualifier: $Qualifier"

Write-Host "Deploying $StackName (no IAM resources)..." -ForegroundColor Cyan
aws cloudformation deploy `
    --stack-name $StackName `
    --template-file $template `
    --parameter-overrides "Qualifier=$Qualifier" `
    --tags "project=lockmaxxing" `
    --no-fail-on-empty-changeset `
    --region $Region @profileArgs
if ($LASTEXITCODE -ne 0) {
    Write-Host ""
    Write-Host "Bootstrap failed. Check the stack events:" -ForegroundColor Red
    Write-Host "  aws cloudformation describe-stack-events --stack-name $StackName --region $Region --max-items 10"
    Write-Host "If the lab blocks this template, use the fallback: .\tools\deploy_fallback.ps1"
    exit 1
}

$bucket = aws cloudformation describe-stacks --stack-name $StackName --region $Region @profileArgs `
    --query "Stacks[0].Outputs[?OutputKey=='BucketName'].OutputValue" --output text
Write-Host ""
Write-Host "Bootstrap complete. Asset bucket: $bucket" -ForegroundColor Green
Write-Host "Next: .\tools\deploy.ps1"
