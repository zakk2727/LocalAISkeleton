using UnityEngine;

public class AriaCoreVisualizer : MonoBehaviour
{
    public enum AriaState { Idle, Thinking, ToolExecution }
    public AriaState currentState = AriaState.Idle;

    [Header("Motion Settings")]
    [SerializeField] private float idleRotationSpeed = 15f;
    [SerializeField] private float activeRotationSpeed = 85f;
    [SerializeField] private float pulseSpeed = 3f;
    [SerializeField] private float pulseIntensity = 0.08f;

    [Header("Glow Colors (HDR)")]
    [ColorUsage(true, true)][SerializeField] private Color idleColor = new Color(0f, 0.94f, 1f) * 2f;       // Cyan
    [ColorUsage(true, true)][SerializeField] private Color thinkingColor = new Color(0.66f, 0.33f, 0.97f) * 3f; // Purple
    [ColorUsage(true, true)][SerializeField] private Color toolColor = new Color(1f, 0.65f, 0f) * 3f;       // Amber

    private Vector3 _baseScale;
    private Material _coreMaterial;

    private void Start()
    {
        _baseScale = transform.localScale;
        _coreMaterial = GetComponent<Renderer>().material;
    }

    private void Update()
    {
        bool isActive = currentState != AriaState.Idle;

        // 1. Rotate faster when processing or running MCP tools
        float rotSpeed = isActive ? activeRotationSpeed : idleRotationSpeed;
        transform.Rotate(new Vector3(0.4f, 1f, 0.2f) * rotSpeed * Time.deltaTime);

        // 2. Rhythmic breathing pulse
        float currentPulseSpeed = isActive ? pulseSpeed * 2.5f : pulseSpeed;
        float scaleOffset = Mathf.Sin(Time.time * currentPulseSpeed) * pulseIntensity;
        transform.localScale = _baseScale + Vector3.one * scaleOffset;

        // 3. Smoothly transition HDR emission glow color
        Color targetColor = idleColor;
        if (currentState == AriaState.Thinking) targetColor = thinkingColor;
        else if (currentState == AriaState.ToolExecution) targetColor = toolColor;

        Color currentEmission = _coreMaterial.GetColor("_RimColor");
        _coreMaterial.SetColor("_RimColor", Color.Lerp(currentEmission, targetColor, Time.deltaTime * 5f));
    }

    public void SetState(AriaState newState)
    {
        currentState = newState;
    }
}
