using System.Collections.Generic;
using UnityEngine;
using UnityEngine.UI;

namespace ARIA.HUD
{
    [RequireComponent(typeof(CanvasRenderer))]
    public class HudLineChartGraphic : MaskableGraphic
    {
        public float lineThickness = 2.4f;
        public Color32 upLineColor = new Color32(92, 224, 138, 255);      // #5CE08A
        public Color32 upFillTopColor = new Color32(92, 224, 138, 55);
        public Color32 upFillBaseColor = new Color32(92, 224, 138, 4);

        public Color32 downLineColor = new Color32(224, 96, 85, 255);     // #E06055
        public Color32 downFillBaseColor = new Color32(224, 96, 85, 4);
        public Color32 downFillBottomColor = new Color32(224, 96, 85, 55);

        public Color32 baselineColor = new Color32(201, 150, 59, 150);    // Muted gold dotted middle line

        private readonly List<float> _values = new List<float>();
        private float _baselineValue = float.NaN;

        public Vector2 LatestPointLocalPos { get; private set; }
        public float LatestValue { get; private set; }
        public bool IsAboveBaseline => float.IsNaN(_baselineValue) || LatestValue >= _baselineValue;

        public void SetSeries(IReadOnlyList<float> values, float baseline = float.NaN)
        {
            _values.Clear();
            if (values != null)
            {
                for (int i = 0; i < values.Count; i++)
                    _values.Add(values[i]);
            }
            _baselineValue = baseline;
            SetVerticesDirty();
        }

        protected override void OnPopulateMesh(VertexHelper vh)
        {
            vh.Clear();
            if (_values.Count == 0) return;

            Rect rect = rectTransform.rect;
            float left = rect.xMin + 8f;
            float right = rect.xMax - 8f;
            float bottom = rect.yMin + 8f;
            float top = rect.yMax - 24f;

            float baseVal = float.IsNaN(_baselineValue) ? _values[0] : _baselineValue;

            // Symmetric range around baseVal keeps the dotted baseline right through the middle
            float maxDelta = 0.0001f;
            for (int i = 0; i < _values.Count; i++)
            {
                float d = Mathf.Abs(_values[i] - baseVal);
                if (d > maxDelta) maxDelta = d;
            }
            float min = baseVal - maxDelta;
            float max = baseVal + maxDelta;
            float range = max - min;
            float baseY = Mathf.Lerp(bottom, top, 0.5f);

            int count = _values.Count;
            Vector2[] pts = new Vector2[count];
            for (int i = 0; i < count; i++)
            {
                float tX = count == 1 ? 0.5f : (float)i / (count - 1);
                float tY = Mathf.Clamp01((_values[i] - min) / range);
                pts[i] = new Vector2(Mathf.Lerp(left, right, tX), Mathf.Lerp(bottom, top, tY));
            }

            LatestPointLocalPos = pts[count - 1];
            LatestValue = _values[count - 1];

            // 1. Dotted horizontal baseline across the middle
            const float dashW = 6f;
            const float gapW = 5f;
            for (float x = left; x < right; x += dashW + gapW)
            {
                float x2 = Mathf.Min(x + dashW, right);
                AddSegmentQuad(vh, new Vector2(x, baseY), new Vector2(x2, baseY), 0.65f, baselineColor);
            }

            if (count == 1)
            {
                DrawDot(vh, pts[0], 4.5f, IsAboveBaseline ? upLineColor : downLineColor);
                return;
            }

            // 2. Shaded fills & line segments split at baseline crossings
            float half = lineThickness * 0.5f;
            for (int i = 0; i < count - 1; i++)
            {
                Vector2 p0 = pts[i];
                Vector2 p1 = pts[i + 1];
                bool above0 = p0.y >= baseY;
                bool above1 = p1.y >= baseY;

                if (above0 == above1)
                {
                    DrawSubSegment(vh, p0, p1, baseY, above0, half);
                }
                else
                {
                    float tCross = Mathf.Clamp01((baseY - p0.y) / (p1.y - p0.y));
                    Vector2 pCross = new Vector2(Mathf.Lerp(p0.x, p1.x, tCross), baseY);
                    DrawSubSegment(vh, p0, pCross, baseY, above0, half);
                    DrawSubSegment(vh, pCross, p1, baseY, above1, half);
                }
            }

            // 3. Highlight dot on latest tick
            DrawDot(vh, LatestPointLocalPos, 4.2f, IsAboveBaseline ? upLineColor : downLineColor);
        }

        private void DrawSubSegment(VertexHelper vh, Vector2 a, Vector2 b, float baseY, bool isUp, float halfThickness)
        {
            Color32 lineCol = isUp ? upLineColor : downLineColor;
            Color32 edgeFill = isUp ? upFillTopColor : downFillBottomColor;
            Color32 baseFill = isUp ? upFillBaseColor : downFillBaseColor;

            Vector2 bA = new Vector2(a.x, baseY);
            Vector2 bB = new Vector2(b.x, baseY);

            int idx = vh.currentVertCount;
            vh.AddVert(bA, baseFill, Vector2.zero);
            vh.AddVert(a, edgeFill, Vector2.zero);
            vh.AddVert(b, edgeFill, Vector2.zero);
            vh.AddVert(bB, baseFill, Vector2.zero);
            vh.AddTriangle(idx, idx + 1, idx + 2);
            vh.AddTriangle(idx, idx + 2, idx + 3);

            AddSegmentQuad(vh, a, b, halfThickness, lineCol);
        }

        private static void AddSegmentQuad(VertexHelper vh, Vector2 p0, Vector2 p1, float half, Color32 col)
        {
            Vector2 dir = p1 - p0;
            if (dir.sqrMagnitude < 0.0001f) return;
            dir.Normalize();
            Vector2 normal = new Vector2(-dir.y, dir.x) * half;

            int idx = vh.currentVertCount;
            vh.AddVert(p0 - normal, col, Vector2.zero);
            vh.AddVert(p0 + normal, col, Vector2.zero);
            vh.AddVert(p1 + normal, col, Vector2.zero);
            vh.AddVert(p1 - normal, col, Vector2.zero);
            vh.AddTriangle(idx, idx + 1, idx + 2);
            vh.AddTriangle(idx, idx + 2, idx + 3);
        }

        private static void DrawDot(VertexHelper vh, Vector2 center, float radius, Color32 col)
        {
            int idx = vh.currentVertCount;
            vh.AddVert(center + new Vector2(-radius, -radius), col, Vector2.zero);
            vh.AddVert(center + new Vector2(-radius, radius), col, Vector2.zero);
            vh.AddVert(center + new Vector2(radius, radius), col, Vector2.zero);
            vh.AddVert(center + new Vector2(radius, -radius), col, Vector2.zero);
            vh.AddTriangle(idx, idx + 1, idx + 2);
            vh.AddTriangle(idx, idx + 2, idx + 3);
        }
    }
}

