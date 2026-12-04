param([string]$RequestFile)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$request = [IO.File]::ReadAllText($RequestFile, [Text.Encoding]::UTF8) | ConvertFrom-Json
$speaker = New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
    $voices = @($speaker.GetInstalledVoices() | Where-Object { $_.Enabled -and $_.VoiceInfo.Culture.Name -eq 'zh-CN' })
    if ($request.voice) { $voices = @($voices | Where-Object { $_.VoiceInfo.Name -eq $request.voice }) }
    if (-not $voices.Length) { throw 'ZH_CN_VOICE_MISSING' }
    $voice = $voices[0].VoiceInfo
    $speaker.SelectVoice($voice.Name)
    $speaker.Rate = [int]$request.rate
    $format = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(24000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)
    foreach ($item in $request.items) {
        $speaker.SetOutputToWaveFile([string]$item.path, $format)
        $speaker.Speak([string]$item.text)
        $speaker.SetOutputToNull()
    }
    $info = @{ engine='System.Speech'; voice=$voice.Name; voice_id=$voice.Id; culture=$voice.Culture.Name; assembly=[System.Speech.Synthesis.SpeechSynthesizer].Assembly.FullName; os=[Environment]::OSVersion.VersionString }
    [Console]::OutputEncoding = [Text.Encoding]::UTF8
    $info | ConvertTo-Json -Compress
} finally { $speaker.Dispose() }
