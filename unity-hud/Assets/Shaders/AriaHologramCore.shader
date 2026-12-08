Shader "ARIA/URP/HologramFilamentCore"
{
    Properties
    {
        [HDR] _CoreColor ("Inner Core Color", Color) = (2.8, 1.4, 0.2, 1.0)
        [HDR] _RimColor ("Outer Filament Rim Color", Color) = (3.5, 1.1, 0.1, 1.0)
        _FresnelPower ("Rim Tightness", Range(0.5, 8.0)) = 3.2
        _ScanlineDensity ("Tech Grid Density", Range(5.0, 120.0)) = 48.0
        _FlowSpeed ("Filament Flow Speed", Float) = 0.65
        _PulseAmplitude ("Audio / State Pulse", Range(0.0, 2.0)) = 0.0
        _BaseAlpha ("Core Opacity", Range(0.0, 1.0)) = 0.45
    }

    SubShader
    {
        Tags 
        { 
            "RenderType" = "Transparent" 
            "Queue" = "Transparent" 
            "RenderPipeline" = "UniversalPipeline" 
        }

        Pass
        {
            Name "HologramForward"
            Blend SrcAlpha One // Additive-style holographic blend
            ZWrite Off
            Cull Back

            HLSLPROGRAM
            #pragma vertex vert
            #pragma fragment frag
            #include "Packages/com.unity.render-pipelines.universal/ShaderLibrary/Core.hlsl"

            struct Attributes
            {
                float4 positionOS : POSITION;
                float3 normalOS : NORMAL;
                float2 uv : TEXCOORD0;
            };

            struct Varyings
            {
                float4 positionHCS : SV_POSITION;
                float3 normalWS : TEXCOORD0;
                float3 viewDirWS : TEXCOORD1;
                float3 localPos : TEXCOORD2;
            };

            CBUFFER_START(UnityPerMaterial)
                float4 _CoreColor;
                float4 _RimColor;
                float _FresnelPower;
                float _ScanlineDensity;
                float _FlowSpeed;
                float _PulseAmplitude;
                float _BaseAlpha;
            CBUFFER_END

            // Lightweight 3D hash for holographic filament shimmer
            float hash31(float3 p)
            {
                p = frac(p * 0.1031);
                p += dot(p, p.yzx + 33.33);
                return frac((p.x + p.y) * p.z);
            }

            float noise3D(float3 x)
            {
                float3 i = floor(x);
                float3 f = frac(x);
                f = f * f * (3.0 - 2.0 * f);
                return lerp(
                    lerp(lerp(hash31(i + float3(0,0,0)), hash31(i + float3(1,0,0)), f.x),
                         lerp(hash31(i + float3(0,1,0)), hash31(i + float3(1,1,0)), f.x), f.y),
                    lerp(lerp(hash31(i + float3(0,0,1)), hash31(i + float3(1,0,1)), f.x),
                         lerp(hash31(i + float3(0,1,1)), hash31(i + float3(1,1,1)), f.x), f.y),
                    f.z
                );
            }

            Varyings vert(Attributes IN)
            {
                Varyings OUT;
                // Subtle vertex displacement driven by audio/thinking pulse
                float wave = noise3D(IN.positionOS.xyz * 4.0 + _Time.y * _FlowSpeed);
                float3 displaced = IN.positionOS.xyz + IN.normalOS * (wave * 0.06 * _PulseAmplitude);

                VertexPositionInputs posInputs = GetVertexPositionInputs(displaced);
                OUT.positionHCS = posInputs.positionCS;
                OUT.normalWS = TransformObjectToWorldNormal(IN.normalOS);
                OUT.viewDirWS = GetWorldSpaceNormalizeViewDir(posInputs.positionWS);
                OUT.localPos = IN.positionOS.xyz;
                return OUT;
            }

            half4 frag(Varyings IN) : SV_Target
            {
                float3 N = normalize(IN.normalWS);
                float3 V = normalize(IN.viewDirWS);

                // Fresnel edge glow
                float ndotv = saturate(dot(N, V));
                float fresnel = pow(1.0 - ndotv, _FresnelPower);

                // Swirling energy filaments
                float n1 = noise3D(IN.localPos * 3.5 + float3(0, _Time.y * _FlowSpeed, 0));
                float n2 = noise3D(IN.localPos * 9.0 - float3(_Time.y * _FlowSpeed * 0.7, 0, _Time.y * 0.3));
                float filament = smoothstep(0.45, 0.85, n1 * 0.65 + n2 * 0.35);

                // Fine holographic scanlines + longitude circuit bands
                float scanline = 0.8 + 0.2 * sin((IN.localPos.y * _ScanlineDensity) + _Time.y * 6.0);
                float circuit = step(0.78, frac(atan2(IN.localPos.z, IN.localPos.x) * 3.8197 + n1 * 0.4));

                float intensity = (fresnel * 1.35 + filament * 0.9 + circuit * 0.35) * scanline;
                intensity *= (1.0 + _PulseAmplitude * 0.85);

                float3 col = lerp(_CoreColor.rgb, _RimColor.rgb, fresnel);
                float alpha = saturate((_BaseAlpha * ndotv + fresnel * 0.75 + filament * 0.4) * scanline);

                return half4(col * intensity, alpha);
            }
            ENDHLSL
        }
    }
}
