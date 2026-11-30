<#
.SYNOPSIS
  Deploy Lockmaxxing to AWS Academy Learner Lab.

.DESCRIPTION
  Uses the project venv (.venv) and the pinned CDK CLI in infra/node_modules.
  Run tools/bootstrap.ps1 once per lab account before the first deploy.

  Current steps (Tasks 1 + 4):
    1. Check tools and credentials
    2. docker build backend/ and push to ECR (repo lockmaxxing/recognizer,
       created with the AWS CLI if missing; unique tag per build)
    3. cdk deploy LockmaxxingHello LockmaxxingRecognizer
    4. Smoke-test: invoke the recognizer with a Victory.jpg fixture

  Later tasks add:
    - Task 7: write dashboard/config.json and aws s3 sync the dashboard

.EXAMPLE
  .\tools\deploy.ps1
  .\tools\deploy.ps1 -SkipInvoke
  .\tools\deploy.ps1 -SkipImage   # reuse the last pushed image (no Docker needed)
#>
[CmdletBinding()]
param(
    [string]$Region = "us-east-1",
    [string]$AwsProfile = "",
    [switch]$SkipInvoke,
    [switch]$SkipImage
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$infra = Join-Path $root "infra"
$venvScripts = Join-Path $root ".venv\Scripts"

# Use the project's own credentials file (Lockmaxxing\.aws\credentials).
. (Join-Path $PSScriptRoot "lab_env.ps1")

# --- 1. Tools and credentials -------------------------------------------------
if (-not (Test-Path (Join-Path $venvScripts "python.exe"))) {
    throw "Missing .venv. Create it first (see README 'Setup')."
}
# Put the venv first on PATH so cdk.json's "python app.py" uses it.
$env:VIRTUAL_ENV = Join-Path $root ".venv"
$env:PATH = "$venvScripts;$env:PATH"

if (-not (Get-Command npx -ErrorAction SilentlyContinue)) {
    throw "Node.js (npx) not found. Install Node.js LTS from https://nodejs.org and reopen the terminal."
}

$env:AWS_REGION = $Region
$env:AWS_DEFAULT_REGION = $Region
$profileArgs = @()
if ($AwsProfile) { $profileArgs = @("--profile", $AwsProfile) }

$account = aws sts get-caller-identity --query Account --output text @profileArgs
if ($LASTEXITCODE -ne 0 -or -not $account) {
    throw "No valid AWS credentials. Start the lab and copy 'AWS Details > AWS CLI' into ~/.aws/credentials."
}
Write-Host "Account: $account  Region: $Region" -ForegroundColor Cyan

Push-Location $infra
try {
    if (-not (Test-Path "node_modules\aws-cdk")) {
        Write-Host "Installing the pinned CDK CLI into infra/node_modules..." -ForegroundColor Cyan
        if (Test-Path "package-lock.json") { npm ci } else { npm install }
        if ($LASTEXITCODE -ne 0) { throw "npm install failed" }
    }

    # --- 2. Build and push the recognizer image (Task 4) ----------------------
    # With Docker installed it builds locally; otherwise it builds in the cloud
    # on a throwaway EC2 instance via tools/build_image.py (no local Docker).
    $repoName = "lockmaxxing/recognizer"
    $registry = "$account.dkr.ecr.$Region.amazonaws.com"
    $imageTag = "latest"

    if (-not $SkipImage) {
        $model = Join-Path $root "backend\recognizer\models\gesture_recognizer.task"
        if (-not (Test-Path $model)) {
            throw "Model missing at $model. Run: python tools\download_model.py"
        }

        if (Get-Command docker -ErrorAction SilentlyContinue) {
            aws ecr describe-repositories --repository-names $repoName @profileArgs *> $null
            if ($LASTEXITCODE -ne 0) {
                Write-Host "Creating ECR repository $repoName..." -ForegroundColor Cyan
                aws ecr create-repository --repository-name $repoName --image-scanning-configuration scanOnPush=true @profileArgs | Out-Null
                if ($LASTEXITCODE -ne 0) { throw "Could not create ECR repository $repoName" }
            }

            # Unique tag per build so CloudFormation sees the Lambda code change.
            $imageTag = Get-Date -Format "yyyyMMdd-HHmmss"
            Write-Host "Building recognizer image ${repoName}:${imageTag} locally..." -ForegroundColor Cyan
            docker build -t "${registry}/${repoName}:${imageTag}" (Join-Path $root "backend")
            if ($LASTEXITCODE -ne 0) { throw "docker build failed" }

            aws ecr get-login-password @profileArgs | docker login --username AWS --password-stdin $registry
            if ($LASTEXITCODE -ne 0) { throw "docker login to ECR failed" }
            docker push "${registry}/${repoName}:${imageTag}"
            if ($LASTEXITCODE -ne 0) { throw "docker push failed" }
        }
        else {
            Write-Host "Docker not found: building the image on a throwaway EC2 instance..." -ForegroundColor Cyan
            $tagFile = Join-Path $env:TEMP "lockmaxxing-image-tag.txt"
            Remove-Item $tagFile -ErrorAction SilentlyContinue
            python (Join-Path $PSScriptRoot "build_image.py") --region $Region --tag-file $tagFile @profileArgs
            if ($LASTEXITCODE -ne 0 -or -not (Test-Path $tagFile)) { throw "EC2 image build failed" }
            $imageTag = (Get-Content $tagFile -Raw).Trim()
            Remove-Item $tagFile -ErrorAction SilentlyContinue
        }
    }
    else {
        # Reuse the newest tag already in ECR.
        $imageTag = aws ecr describe-images --repository-name $repoName `
            --query "sort_by(imageDetails,&imagePushedAt)[-1].imageTags[0]" --output text @profileArgs
        if ($LASTEXITCODE -ne 0 -or -not $imageTag -or $imageTag -eq "None") {
            throw "No image found in $repoName. Run once without -SkipImage."
        }
        Write-Host "Reusing image ${repoName}:${imageTag}" -ForegroundColor Cyan
    }

    # --- 3. CDK deploy ---------------------------------------------------------
    Write-Host "Deploying LockmaxxingHello + LockmaxxingRecognizer..." -ForegroundColor Cyan
    npx cdk deploy LockmaxxingHello LockmaxxingRecognizer `
        -c "recognizer:imageTag=$imageTag" --outputs-file cdk-outputs.json @profileArgs
    if ($LASTEXITCODE -ne 0) {
        throw "cdk deploy failed. If the error mentions the bootstrap bucket or /cdk-bootstrap/ parameter, run .\tools\bootstrap.ps1 first."
    }

    $outputs = Get-Content "cdk-outputs.json" -Raw | ConvertFrom-Json
    $functionName = $outputs.LockmaxxingRecognizer.RecognizerFunctionName

    # --- (Task 7) Dashboard config + s3 sync: added later --------------------
}
finally {
    Pop-Location
}

# --- 4. Smoke test: recognize a fixture image -----------------------------------
if (-not $SkipInvoke) {
    Write-Host "Invoking $functionName with Victory.jpg..." -ForegroundColor Cyan
    $fixture = Join-Path $root "backend\tests\fixtures\public\Victory.jpg"
    $payloadFile = Join-Path $env:TEMP "lockmaxxing-recognizer-payload.json"
    $outFile = Join-Path $env:TEMP "lockmaxxing-recognizer-response.json"

    $imageB64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes($fixture))
    @{ thing_name = "deploy-smoke-test"; image_b64 = $imageB64 } |
        ConvertTo-Json -Compress | Set-Content -Path $payloadFile -Encoding ascii

    aws lambda invoke --function-name $functionName `
        --cli-binary-format raw-in-base64-out --payload "file://$payloadFile" $outFile @profileArgs | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Lambda invoke failed" }
    Get-Content $outFile -Raw | Write-Host
    Write-Host 'Expected: "gesture": "Victory" with "decision": "progress" (first invoke).' -ForegroundColor Cyan
    Remove-Item $payloadFile, $outFile -ErrorAction SilentlyContinue
}

Write-Host "Deploy complete." -ForegroundColor Green
