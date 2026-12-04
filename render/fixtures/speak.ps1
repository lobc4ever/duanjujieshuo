param([string]$TextFile, [string]$WaveFile)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$speaker = New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
    $voice = $speaker.GetInstalledVoices() | Where-Object { $_.Enabled -and $_.VoiceInfo.Culture.Name -eq 'zh-CN' } | Select-Object -First 1
    if (-not $voice) { throw 'Install a zh-CN desktop voice or generate the tone fixture.' }
    $speaker.SelectVoice($voice.VoiceInfo.Name)
    $speaker.SetOutputToWaveFile($WaveFile)
    $speaker.Speak([IO.File]::ReadAllText($TextFile, [Text.Encoding]::UTF8))
} finally {
    $speaker.Dispose()
}
