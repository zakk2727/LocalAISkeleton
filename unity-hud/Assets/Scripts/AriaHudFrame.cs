using UnityEngine;
using UnityEngine.UI;

namespace ARIA.HUD
{
    [RequireComponent(typeof(RectTransform))]
    public class AriaHudFrame : MonoBehaviour
    {
        [Header("Golden HUD Theme")]
        [SerializeField] private Color linePrimary = new Color32(232, 155, 60, 170);
        [SerializeField] private Color lineSubtle = new Color32(122, 70, 20, 110);

        [Header("Frame Dimensions")]
        [SerializeField] private float screenPadding = 28f;
        [SerializeField] private float bracketLength = 46f;
        [SerializeField] private float lineThickness = 1.5f;

        private RectTransform _reticleRoot;

        private void Start()
        {
            BuildCornerBrackets();
            BuildTopLeftHeaderRule();
            BuildBottomRightReticle();
        }

        private void Update()
        {
            if (_reticleRoot != null)
            {
                _reticleRoot.Rotate(0f, 0f, -12f * Time.deltaTime);
            }
        }

        private void BuildCornerBrackets()
        {
            // Four corners: (anchorX, anchorY, dirX, dirY)
            Vector4[] corners =
            {
                new Vector4(0f, 1f,  1f, -1f), // Top-Left
                new Vector4(1f, 1f, -1f, -1f), // Top-Right
                new Vector4(0f, 0f,  1f,  1f), // Bottom-Left
                new Vector4(1f, 0f, -1f,  1f)  // Bottom-Right
            };

            for (int i = 0; i < corners.Length; i++)
            {
                Vector2 anchor = new Vector2(corners[i].x, corners[i].y);
                Vector2 dir = new Vector2(corners[i].z, corners[i].w);
                Vector2 origin = new Vector2(dir.x * screenPadding, dir.y * screenPadding);

                // Horizontal leg
                CreateLine($"Bracket_{i}_H", anchor, origin + new Vector2(dir.x * bracketLength * 0.5f, 0f),
                    new Vector2(bracketLength, lineThickness), linePrimary);

                // Vertical leg
                CreateLine($"Bracket_{i}_V", anchor, origin + new Vector2(0f, dir.y * bracketLength * 0.5f),
                    new Vector2(lineThickness, bracketLength), linePrimary);
            }
        }

        private void BuildTopLeftHeaderRule()
        {
            Vector2 topLeft = new Vector2(0f, 1f);
            float yOffset = -(screenPadding + 14f);

            // Segmented accent bar
            CreateLine("HeaderBlock_1", topLeft, new Vector2(screenPadding + 42f, yOffset), new Vector2(36f, 4f), linePrimary);
            CreateLine("HeaderBlock_2", topLeft, new Vector2(screenPadding + 68f, yOffset), new Vector2(8f, 4f), lineSubtle);
            // Long thin horizontal rule extending across the top
            CreateLine("HeaderRule", topLeft, new Vector2(screenPadding + 240f, yOffset), new Vector2(320f, 1f), lineSubtle);
        }

        private void BuildBottomRightReticle()
        {
            GameObject holder = new GameObject("BottomRightReticle", typeof(RectTransform));
            holder.transform.SetParent(transform, false);
            _reticleRoot = holder.GetComponent<RectTransform>();
            _reticleRoot.anchorMin = new Vector2(1f, 0f);
            _reticleRoot.anchorMax = new Vector2(1f, 0f);
            _reticleRoot.anchoredPosition = new Vector2(-(screenPadding + 48f), screenPadding + 86f);
            _reticleRoot.sizeDelta = new Vector2(64f, 64f);

            // Crosshair ticks around the bottom-right telemetry anchor
            for (int i = 0; i < 8; i++)
            {
                float angle = i * 45f;
                GameObject tick = CreateLine($"ReticleTick_{i}", new Vector2(0.5f, 0.5f), Vector2.zero,
                    new Vector2(i % 2 == 0 ? 10f : 5f, 1.2f), i % 2 == 0 ? linePrimary : lineSubtle);
                tick.transform.SetParent(_reticleRoot, false);
                tick.GetComponent<RectTransform>().localRotation = Quaternion.Euler(0f, 0f, angle);
                tick.GetComponent<RectTransform>().anchoredPosition =
                    new Vector2(Mathf.Cos(angle * Mathf.Deg2Rad), Mathf.Sin(angle * Mathf.Deg2Rad)) * 24f;
            }
        }

        private GameObject CreateLine(string objName, Vector2 anchor, Vector2 anchoredPos, Vector2 size, Color color)
        {
            GameObject go = new GameObject(objName, typeof(RectTransform), typeof(Image));
            go.transform.SetParent(transform, false);

            RectTransform rt = go.GetComponent<RectTransform>();
            rt.anchorMin = anchor;
            rt.anchorMax = anchor;
            rt.pivot = new Vector2(0.5f, 0.5f);
            rt.anchoredPosition = anchoredPos;
            rt.sizeDelta = size;

            Image img = go.GetComponent<Image>();
            img.color = color;
            img.raycastTarget = false; // Never block clicks on UI panels
            return go;
        }
    }
}
