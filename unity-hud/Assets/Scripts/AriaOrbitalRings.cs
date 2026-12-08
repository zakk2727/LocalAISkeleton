using System.Collections.Generic;
using UnityEngine;

namespace ARIA.HUD
{
    public class AriaOrbitalRings : MonoBehaviour
    {
        public enum CoreState { Idle, Thinking, ToolExecution, Speaking }

        [Header("Core References")]
        [SerializeField] private Renderer coreSphereRenderer;
        [SerializeField] private ParticleSystem filamentParticles;

        [Header("Ring Generation")]
        [SerializeField] private Material lineMaterial; // URP Particles/Unlit Additive
        [SerializeField] private int arcCount = 14;
        [SerializeField] private float minRadius = 1.45f;
        [SerializeField] private float maxRadius = 2.05f;

        [Header("HDR Palette")]
        [ColorUsage(true, true)] public Color idleColor = new Color(2.4f, 1.15f, 0.15f, 1f);
        [ColorUsage(true, true)] public Color thinkingColor = new Color(3.2f, 1.65f, 0.25f, 1f);
        [ColorUsage(true, true)] public Color toolColor = new Color(3.5f, 0.85f, 0.10f, 1f);

        private struct ArcElement
        {
            public Transform pivot;
            public LineRenderer line;
            public Vector3 rotationAxis;
            public float baseSpeed;
        }

        private readonly List<ArcElement> _arcs = new List<ArcElement>();
        private MaterialPropertyBlock _propBlock;
        private CoreState _currentState = CoreState.Idle;
        private float _audioPulse;
        private float _smoothedPulse;
        private float _smoothedSpeed = 1.0f;


        private static readonly int PulseAmpID = Shader.PropertyToID("_PulseAmplitude");
        private static readonly int RimColorID = Shader.PropertyToID("_RimColor");

        private void Awake()
        {
            _propBlock = new MaterialPropertyBlock();
            BuildSegmentedRings();
            BuildCalibrationTicks(2.15f, 72);
        }

        public void SetState(CoreState newState) => _currentState = newState;

        public void SetAudioAmplitude(float rms) => _audioPulse = Mathf.Clamp01(rms * 4.5f);

        private void BuildSegmentedRings()
        {
            Random.InitState(42); // Deterministic tech layout

            for (int i = 0; i < arcCount; i++)
            {
                GameObject go = new GameObject($"TechArc_{i:00}");
                go.transform.SetParent(transform, false);
                go.transform.localRotation = Quaternion.Euler(
                    Random.Range(-65f, 65f),
                    Random.Range(0f, 360f),
                    Random.Range(-35f, 35f)
                );

                LineRenderer lr = go.AddComponent<LineRenderer>();
                lr.useWorldSpace = false;
                lr.material = lineMaterial;
                lr.startColor = idleColor;
                lr.endColor = idleColor * 0.4f;

                float radius = Mathf.Lerp(minRadius, maxRadius, (float)i / arcCount);
                float sweepAngle = Random.Range(35f, 130f);
                int segments = Mathf.Max(12, Mathf.RoundToInt(sweepAngle / 3f));

                lr.widthMultiplier = (i % 3 == 0) ? 0.018f : 0.008f;
                lr.positionCount = segments + 1;

                for (int s = 0; s <= segments; s++)
                {
                    float rad = Mathf.Deg2Rad * (sweepAngle * s / segments);
                    lr.SetPosition(s, new Vector3(Mathf.Cos(rad) * radius, Mathf.Sin(rad) * radius, 0f));
                }

                _arcs.Add(new ArcElement
                {
                    pivot = go.transform,
                    line = lr,
                    rotationAxis = Random.onUnitSphere,
                    baseSpeed = Random.Range(8f, 28f) * (i % 2 == 0 ? 1f : -1f)
                });
            }
        }

        private void BuildCalibrationTicks(float radius, int tickCount)
        {
            GameObject tickHolder = new GameObject("OuterCalibrationTicks");
            tickHolder.transform.SetParent(transform, false);

            for (int i = 0; i < tickCount; i++)
            {
                // Leave clean gaps like a targeting reticle
                if (i % 18 > 12) continue;

                float angle = (360f / tickCount) * i * Mathf.Deg2Rad;
                Vector3 dir = new Vector3(Mathf.Cos(angle), Mathf.Sin(angle), 0f);
                float len = (i % 6 == 0) ? 0.09f : 0.04f;

                GameObject tickGo = new GameObject($"Tick_{i}");
                tickGo.transform.SetParent(tickHolder.transform, false);

                LineRenderer lr = tickGo.AddComponent<LineRenderer>();
                lr.useWorldSpace = false;
                lr.material = lineMaterial;
                lr.widthMultiplier = 0.006f;
                lr.startColor = idleColor * 0.7f;
                lr.endColor = idleColor * 0.2f;
                lr.positionCount = 2;
                lr.SetPosition(0, dir * radius);
                lr.SetPosition(1, dir * (radius + len));
            }
        }

        private void Update()
        {
            float targetPulse = _currentState switch
            {
                CoreState.Thinking => 0.55f + 0.25f * Mathf.Sin(Time.time * 5f),
                CoreState.ToolExecution => 0.75f,
                CoreState.Speaking => _audioPulse,
                _ => 0.12f + 0.06f * Mathf.Sin(Time.time * 1.8f)
            };

            _smoothedPulse = Mathf.Lerp(_smoothedPulse, targetPulse, Time.deltaTime * 14f);

            Color activeColor = _currentState switch
            {
                CoreState.Thinking => thinkingColor,
                CoreState.ToolExecution => toolColor,
                _ => idleColor
            };

            float targetSpeed = 0.55f; // Calm resting drift when Idle
            switch (_currentState)
            {
                case CoreState.Thinking:
                    targetSpeed = 2.0f;
                    break;
                case CoreState.ToolExecution:
                    targetSpeed = 2.6f;
                    break;
                case CoreState.Speaking:
                    targetSpeed = 1.0f + _smoothedPulse * 1.4f;
                    break;
            }

            // Smoothly ease speed up and down (slower deceleration when finishing)
            float lerpRate = targetSpeed < _smoothedSpeed ? 2.2f : 6.0f;
            _smoothedSpeed = Mathf.Lerp(_smoothedSpeed, targetSpeed, Time.deltaTime * lerpRate);

            for (int i = 0; i < _arcs.Count; i++)
            {
                _arcs[i].pivot.Rotate(_arcs[i].rotationAxis, _arcs[i].baseSpeed * _smoothedSpeed * Time.deltaTime, Space.Self);
                _arcs[i].line.startColor = activeColor;
                _arcs[i].line.endColor = activeColor * 0.35f;
            }
            /*
            float speedMultiplier = _currentState switch
            {
                CoreState.Thinking => 2.4f,
                CoreState.ToolExecution => 3.1f,
                CoreState.Speaking => 1.2f + _smoothedPulse * 2.0f,
                _ => 1.0f
            };
            
            // Rotate arcs
            for (int i = 0; i < _arcs.Count; i++)
            {
                _arcs[i].pivot.Rotate(_arcs[i].rotationAxis, _arcs[i].baseSpeed * speedMultiplier * Time.deltaTime, Space.Self);
                _arcs[i].line.startColor = activeColor;
                _arcs[i].line.endColor = activeColor * 0.35f;
            }
            */
            // Update Core Shader properties without allocating new materials
            if (coreSphereRenderer != null)
            {
                coreSphereRenderer.GetPropertyBlock(_propBlock);
                _propBlock.SetFloat(PulseAmpID, _smoothedPulse);
                _propBlock.SetColor(RimColorID, activeColor);
                coreSphereRenderer.SetPropertyBlock(_propBlock);
            }

            // Boost filament emission during speech/thinking
            if (filamentParticles != null)
            {
                var emission = filamentParticles.emission;
                emission.rateOverTime = 220f + (_smoothedPulse * 260f);
            }
        }
    }
}
