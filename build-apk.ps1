# Rebuilds MultiCast.apk from the android folder (needs JDK 17 and the Android SDK).
$ErrorActionPreference = 'Stop'
Set-Location "$PSScriptRoot\android"
if (-not $env:JAVA_HOME) { $env:JAVA_HOME = (Get-ChildItem 'C:\Program Files\Eclipse Adoptium' -Directory | Where-Object Name -like 'jdk-17*' | Select-Object -First 1).FullName }
if (-not $env:ANDROID_HOME -and -not (Test-Path local.properties)) { $env:ANDROID_HOME = "$env:LOCALAPPDATA\Android\Sdk" }
.\gradlew.bat assembleRelease
Copy-Item app\build\outputs\apk\release\app-release.apk ..\MultiCast.apk -Force
Write-Host "Built MultiCast.apk" -ForegroundColor Green
