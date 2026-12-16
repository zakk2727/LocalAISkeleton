using System;
using System.Collections.Concurrent;
using UnityEngine;

namespace ARIA.HUD
{
    [RequireComponent(typeof(AudioSource))]
    public class AriaVoicePlayer : MonoBehaviour
    {
        [Header("Core Visual Sync")]
        public AriaOrbitalRings orbitalRings;
        [Range(0f, 1.5f)] public float outputGain = 1.0f;
        public bool muteVoice = false;

        [Range(0f, 300f)] public float preBufferMs = 100f;
        private volatile bool _buffering = true;

        private const int BackendSampleRate = 24000;
        private int _unitySampleRate = 48000;
        private readonly ConcurrentQueue<float> _sampleQueue = new ConcurrentQueue<float>();
        private float _lastSample;
        private float _resamplePhase;
        private volatile float _currentRms;
        private volatile bool _isPlayingAudio;
        private bool _wasPlayingLastFrame;
        public bool IsPlaying => _isPlayingAudio && !muteVoice;
        public float CurrentOutputRms => (_isPlayingAudio && !muteVoice) ? _currentRms : 0f;


        private void Awake()
        {
            _unitySampleRate = AudioSettings.outputSampleRate;
            AudioSource src = GetComponent<AudioSource>();
            src.playOnAwake = true;
            src.loop = true;
            src.spatialBlend = 0f; // 2D crisp HUD voice

            // Feed a silent procedural clip so Unity invokes OnAudioFilterRead continuously
            AudioClip dummy = AudioClip.Create("AriaVoiceStream", _unitySampleRate, 1, _unitySampleRate, false);
            src.clip = dummy;
            src.Play();
        }

        private void Update()
        {
            if (orbitalRings == null) return;

            bool active = _isPlayingAudio && !muteVoice;
            if (active)
            {
                orbitalRings.SetState(AriaOrbitalRings.CoreState.Speaking);
                orbitalRings.SetAudioAmplitude(_currentRms);
            }
            else
            {
                orbitalRings.SetAudioAmplitude(0f);
                if (_wasPlayingLastFrame)
                {
                    orbitalRings.SetState(AriaOrbitalRings.CoreState.Idle);
                }
            }
            _wasPlayingLastFrame = active;
        }

        public void EnqueueBase64Pcm16(string base64Data, int sampleRate)
        {
            if (muteVoice || string.IsNullOrEmpty(base64Data)) return;

            byte[] pcmBytes;
            try
            {
                pcmBytes = Convert.FromBase64String(base64Data);
            }
            catch (Exception ex)
            {
                Debug.LogWarning("[ARIA-TTS] Base64 decode failed: " + ex.Message);
                return;
            }

            int srcRate = sampleRate > 0 ? sampleRate : BackendSampleRate;
            double step = (double)srcRate / _unitySampleRate;
            int sampleCount = pcmBytes.Length / 2;

            for (int i = 0; i < sampleCount; i++)
            {
                short s16 = (short)(pcmBytes[i * 2] | (pcmBytes[i * 2 + 1] << 8));
                float sample = (s16 / 32768f) * outputGain;

                // Linear resample from 24kHz to Unity's native output rate (typically 48kHz)
                while (_resamplePhase < 1.0f)
                {
                    float interpolated = Mathf.Lerp(_lastSample, sample, _resamplePhase);
                    _sampleQueue.Enqueue(interpolated);
                    _resamplePhase += (float)step;
                }
                _resamplePhase -= 1.0f;
                _lastSample = sample;
            }
        }

        public void StopAndClear()
        {
            while (_sampleQueue.TryDequeue(out _)) { }
            _currentRms = 0f;
            _isPlayingAudio = false;
            _buffering = true;
            _lastSample = 0f;
            _resamplePhase = 0f;
        }

        private void OnAudioFilterRead(float[] data, int channels)
        {
            int frames = data.Length / channels;
            double sumSquares = 0.0;
            int readCount = 0;

            int minSamples = Mathf.RoundToInt(_unitySampleRate * (preBufferMs / 1000f));
            if (_buffering)
            {
                if (_sampleQueue.Count < minSamples)
                {
                    Array.Clear(data, 0, data.Length);
                    _currentRms = 0f;
                    _isPlayingAudio = false;
                    return;
                }
                _buffering = false;
            }

            for (int f = 0; f < frames; f++)
            {
                float sample = 0f;
                if (!muteVoice && _sampleQueue.TryDequeue(out float s))
                {
                    sample = s;
                    sumSquares += sample * sample;
                    readCount++;
                }

                for (int c = 0; c < channels; c++)
                {
                    data[f * channels + c] = sample;
                }
            }

            if (readCount > 0)
            {
                _currentRms = Mathf.Sqrt((float)(sumSquares / readCount));
                _isPlayingAudio = true;
            }
            else
            {
                _currentRms = 0f;
                _isPlayingAudio = false;
                _buffering = true;
            }
        }
    }
}
