using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Text;
using TMPro;
using UnityEngine;
using UnityEngine.Networking;

namespace ARIA.HUD
{
    public class AriaVoiceRecorder : MonoBehaviour
    {
        [Header("Core References")]
        public AriaHudFeatureManager featureManager;
        public AriaWebSocketClient wsClient;
        public AriaVoicePlayer voicePlayer;
        public TextMeshProUGUI micButtonLabel;

        [Header("VAD & Capture Tuning")]
        public bool micListening = false;
        [Range(0.00005f, 0.05f)] public float idleVadThreshold = 0.0045f;
        [Range(0.0005f, 0.5f)] public float speakingVadThreshold = 0.12f;
        public float speakerBleedRatio = 0.85f;
        private float _peakSpeakerRms;
        public float speechConfirmSeconds = 0.06f;
        public float silenceHangoverSeconds = 0.36f;
        public float maxUtteranceSeconds = 15f;
        public float preRollSeconds = 0.25f;

        private const int SampleRate = 16000;
        private const int RingBufferSeconds = 30;
        private string _micDevice;
        private AudioClip _micClip;
        private int _lastSamplePos;

        private bool _isCapturingSpeech;
        private float _aboveThresholdTimer;
        private float _silenceTimer;
        private float _utteranceTimer;
        private readonly System.Collections.Generic.List<float> _utteranceSamples = new System.Collections.Generic.List<float>(48000 * 10);
        private float[] _readScratch = new float[4096];
        private float _postPlaybackCooldownTimer;

        [Header("Live Diagnostics (Read-Only)")]
        public string activeDeviceName;
        public int activeSampleRate;
        public float currentRms;
        public float currentVadLevel;
        public bool isSpeechDetected;

        private const int TargetSampleRate = 16000;
        
        private readonly List<float> _preRollBuffer = new List<float>(16384);

        [Serializable]
        private class SttResponse { public string text; }

        [Serializable]
        private class VoiceAudioPayload
        {
            public string type = "voice_audio";
            public string session_id;
            public string model_name;
            public string reasoning_effort;
            public string data;
        }

        private void Start()
        {
            if (micListening)
                StartMicLoop();
            RefreshButtonVisual();
        }

        private void OnDisable()
        {
            StopMicLoop();
        }

        public void ToggleMicListening()
        {
            micListening = !micListening;
            if (micListening)
                StartMicLoop();
            else
                StopMicLoop();

            RefreshButtonVisual();
        }

        private void RefreshButtonVisual()
        {
            if (micButtonLabel == null) return;
            micButtonLabel.text = micListening ? "[MIC // LIVE]" : "[MIC // OFF]";
            micButtonLabel.color = micListening ? AriaHudTheme.StatusRunning : AriaHudTheme.GoldMuted;
        }

        private void StartMicLoop()
        {
            if (Microphone.devices == null || Microphone.devices.Length == 0)
            {
                Debug.LogWarning("[ARIA-STT] No microphone devices found by Unity.");
                micListening = false;
                return;
            }

            _micDevice = Microphone.devices[0];
            activeDeviceName = _micDevice;

            Microphone.GetDeviceCaps(_micDevice, out int minFreq, out int maxFreq);
            activeSampleRate = (minFreq == 0 && maxFreq == 0)
                ? TargetSampleRate
                : Mathf.Clamp(TargetSampleRate, minFreq, maxFreq);

            _micClip = Microphone.Start(_micDevice, true, RingBufferSeconds, activeSampleRate);
            _lastSamplePos = 0;
            _isCapturingSpeech = false;
            _aboveThresholdTimer = 0f;
            _silenceTimer = 0f;
            _postPlaybackCooldownTimer = 0f;
            _preRollBuffer.Clear();
            _utteranceSamples.Clear();

            Debug.Log($"[ARIA-STT] Started '{_micDevice}' @ {activeSampleRate} Hz");
        }

        private void StopMicLoop()
        {
            if (!string.IsNullOrEmpty(_micDevice) && Microphone.IsRecording(_micDevice))
                Microphone.End(_micDevice);

            _micClip = null;
            _isCapturingSpeech = false;
            _postPlaybackCooldownTimer = 0f;
            _preRollBuffer.Clear();
            _utteranceSamples.Clear();
        }

        private void Update()
        {
            if (!micListening || _micClip == null) return;

            int currentPos = Microphone.GetPosition(_micDevice);
            if (currentPos < 0 || currentPos == _lastSamplePos) return;

            int totalSamples = _micClip.samples;
            int available = currentPos > _lastSamplePos
                ? (currentPos - _lastSamplePos)
                : (totalSamples - _lastSamplePos + currentPos);

            if (_readScratch.Length < available)
                _readScratch = new float[available];

            _micClip.GetData(_readScratch, _lastSamplePos);
            _lastSamplePos = currentPos;

            double sumSq = 0.0;
            float peakAbs = 0f;
            for (int i = 0; i < available; i++)
            {
                float s = _readScratch[i];
                sumSq += s * s;
                float a = s < 0f ? -s : s;
                if (a > peakAbs) peakAbs = a;
            }

            float rms = Mathf.Sqrt((float)(sumSq / available));
            // Combine RMS energy with transient peak so natural speech consonants trigger easily
            float vadLevel = Mathf.Max(rms * 1.5f, peakAbs * 0.35f);

            currentRms = rms;
            currentVadLevel = vadLevel;
            isSpeechDetected = _isCapturingSpeech;

            float dt = Time.deltaTime;
            float speakerRms = (voicePlayer != null) ? voicePlayer.CurrentOutputRms : 0f;
            bool ariaSpeaking = (voicePlayer != null && voicePlayer.IsPlaying) || speakerRms > 0.001f;

            if (ariaSpeaking)
            {
                _postPlaybackCooldownTimer = 0.85f;
                _peakSpeakerRms = Mathf.Max(_peakSpeakerRms * 0.96f, speakerRms);
            }
            else if (_postPlaybackCooldownTimer > 0f)
            {
                _postPlaybackCooldownTimer -= dt;
                _peakSpeakerRms *= 0.85f;
            }
            else
            {
                _peakSpeakerRms = 0f;
            }

            float dynamicFloor = Mathf.Max(speakingVadThreshold, _peakSpeakerRms * speakerBleedRatio);
            float activeThreshold = (ariaSpeaking || _postPlaybackCooldownTimer > 0f)
                ? dynamicFloor
                : idleVadThreshold;

            if (!_isCapturingSpeech)
            {
                if (ariaSpeaking || _postPlaybackCooldownTimer > 0f)
                {
                    // Never buffer ARIA's own speaker output into pre-roll
                    _preRollBuffer.Clear();
                }

                if (vadLevel >= activeThreshold)
                {
                    if (!ariaSpeaking && _postPlaybackCooldownTimer <= 0f)
                        AppendSamplesToPreRollUnbounded(_readScratch, available);
                    else
                        AppendSamples(_readScratch, available); // Only capture YOUR barge-in voice, not pre-roll
                    
                    _aboveThresholdTimer += dt;

                    if (_aboveThresholdTimer >= speechConfirmSeconds)
                    {
                        _isCapturingSpeech = true;
                        _silenceTimer = 0f;
                        _utteranceTimer = _aboveThresholdTimer;

                        _utteranceSamples.Clear();
                        _utteranceSamples.AddRange(_preRollBuffer);
                        _preRollBuffer.Clear();

                        Debug.Log($"[ARIA-STT] Speech onset (level={vadLevel:F6} >= {activeThreshold:F6})");

                        if (voicePlayer != null && voicePlayer.IsPlaying)
                            voicePlayer.StopAndClear();
                        if (wsClient != null)
                            wsClient.SendRawJson("{\"type\":\"voice_interrupt\"}");
                    }
                }
                else
                {
                    // Smooth decay instead of hard reset so brief consonant dips don't block onset
                    AppendToPreRoll(_readScratch, available);
                    _aboveThresholdTimer = Mathf.Max(0f, _aboveThresholdTimer - dt * 2.5f);
                }
            }
            else
            {
                AppendSamples(_readScratch, available);
                _utteranceTimer += dt;

                float holdThreshold = activeThreshold * 0.7f;
                if (vadLevel < holdThreshold)
                    _silenceTimer += dt;
                else
                    _silenceTimer = 0f;

                if (_silenceTimer >= silenceHangoverSeconds || _utteranceTimer >= maxUtteranceSeconds)
                {
                    float[] clipSamples = _utteranceSamples.ToArray();
                    _utteranceSamples.Clear();
                    _isCapturingSpeech = false;
                    _aboveThresholdTimer = 0f;
                    _silenceTimer = 0f;

                    if (clipSamples.Length > activeSampleRate / 5) // >200ms
                    {
                        byte[] wavBytes = EncodePcm16Wav(clipSamples, activeSampleRate);
                        SendWavOverWebSocket(wavBytes);
                    }
                }
            }
        }

        private void AppendToPreRoll(float[] src, int count)
        {
            int maxPreRollSamples = Mathf.Max(1, Mathf.RoundToInt(activeSampleRate * preRollSeconds));
            for (int i = 0; i < count; i++)
                _preRollBuffer.Add(src[i]);

            int excess = _preRollBuffer.Count - maxPreRollSamples;
            if (excess > 0)
                _preRollBuffer.RemoveRange(0, excess);
        }

        private void AppendSamplesToPreRollUnbounded(float[] src, int count)
        {
            for (int i = 0; i < count; i++)
                _preRollBuffer.Add(src[i]);
        }

        private void SendWavOverWebSocket(byte[] wavBytes)
        {
            if (wsClient == null || featureManager == null) return;

            string json = JsonUtility.ToJson(new VoiceAudioPayload
            {
                type = "voice_audio",
                session_id = featureManager.ActiveSessionId,
                model_name = featureManager.SelectedModelName,
                reasoning_effort = featureManager.SelectedReasoningEffort,
                data = Convert.ToBase64String(wavBytes)
            });
            wsClient.SendRawJson(json);
        }

        private void AppendSamples(float[] src, int count)
        {
            for (int i = 0; i < count; i++)
                _utteranceSamples.Add(src[i]);
        }

        private IEnumerator SendForTranscriptionRoutine(byte[] wavBytes)
        {
            if (featureManager == null) yield break;

            string url = featureManager.httpBaseUrl.TrimEnd('/') + "/stt/transcribe";
            WWWForm form = new WWWForm();
            form.AddBinaryData("file", wavBytes, "mic.wav", "audio/wav");

            using (UnityWebRequest req = UnityWebRequest.Post(url, form))
            {
                yield return req.SendWebRequest();
                if (req.result != UnityWebRequest.Result.Success)
                {
                    Debug.LogWarning($"[ARIA-STT] Request failed: {req.error}");
                    yield break;
                }

                SttResponse resp = JsonUtility.FromJson<SttResponse>(req.downloadHandler.text);
                string text = resp != null ? resp.text : "";
                Debug.Log($"[ARIA-STT] Transcribed: \"{text}\"");
                if (!string.IsNullOrWhiteSpace(text))
                {
                    featureManager.SubmitVoicePrompt(text);
                }

            }
        }

        private static byte[] EncodePcm16Wav(float[] samples, int sampleRate)
        {
            int step = Mathf.Max(1, sampleRate / TargetSampleRate);
            int outRate = sampleRate / step;
            int outSamples = samples.Length / step;
            int byteCount = outSamples * 2;

            float peak = 0f;
            for (int i = 0; i < samples.Length; i += step)
            {
                float abs = Mathf.Abs(samples[i]);
                if (abs > peak) peak = abs;
            }
            float gain = (peak > 1e-5f) ? Mathf.Min(0.85f / peak, 25f) : 1f;
            using (MemoryStream ms = new MemoryStream(44 + byteCount))
            using (BinaryWriter bw = new BinaryWriter(ms))
            {
                bw.Write(Encoding.ASCII.GetBytes("RIFF"));
                bw.Write(36 + byteCount);
                bw.Write(Encoding.ASCII.GetBytes("WAVE"));
                bw.Write(Encoding.ASCII.GetBytes("fmt "));
                bw.Write(16);
                bw.Write((short)1);
                bw.Write((short)1);
                bw.Write(outRate);
                bw.Write(outRate * 2);
                bw.Write((short)2);
                bw.Write((short)16);
                bw.Write(Encoding.ASCII.GetBytes("data"));
                bw.Write(byteCount);
                for (int i = 0; i + step <= samples.Length; i += step)
                {
                    short pcm = (short)(Mathf.Clamp(samples[i] * gain, -1f, 1f) * 32767f);
                    bw.Write(pcm);
                }
                return ms.ToArray();
            }
        }
    }
}