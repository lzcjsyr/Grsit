import { useEffect, useState } from "react";
import { useI18n } from "../i18n";
import type { Detail, SavedVoice } from "../types";
import { SavedVoiceSelect, VoiceSource } from "./VoiceSource";
import type { Settings } from "../types";

type Props = {
  settings: Settings[string];
  disabled: boolean;
  onChange: (patch: Record<string, unknown>) => Promise<boolean>;
};

/** Keep intermediate numeric input local; persist a valid value on blur or Enter. */
function NumberSetting({ label, value, min, max, disabled, onSave }: {
  label: string; value: number; min: number; max?: number; disabled: boolean;
  onSave: (value: number) => Promise<boolean>;
}) {
  const [draft, setDraft] = useState(String(value));
  useEffect(() => setDraft(String(value)), [value]);
  return <label className="field"><span>{label}</span>
    <input type="number" aria-label={label} value={draft} min={min} max={max} step={1} disabled={disabled}
      onChange={(e) => setDraft(e.target.value)}
      onKeyDown={(e) => { if (e.key === "Enter") e.currentTarget.blur(); }}
      onBlur={async (e) => {
        const next = e.currentTarget.valueAsNumber;
        if (!e.currentTarget.validity.valid || !Number.isInteger(next)) { setDraft(String(value)); return; }
        if (next !== value && !await onSave(next)) setDraft(String(value));
      }} />
  </label>;
}

export function SegmentationControls({ settings, disabled, onChange }: Props) {
  const { t } = useI18n();
  const mode = (settings.split_mode ?? "manual") === "manual" ? "manual" : "punctuation";
  const hints: Record<string, string> = {
    punctuation: "Each period, question mark, exclamation mark or semicolon ends a segment, in English or Chinese. Decimal numbers stay together.",
    manual: "Each manuscript line becomes a segment. Lines ending in 【motion】 become motion segments.",
  };
  return <div className="segmentation-controls" role="group" aria-label={t("Segmentation controls")}>
    <select aria-label={t("Split method")} value={mode} disabled={disabled}
      title={`${t("Split method")}: ${t(hints[mode] || hints.punctuation)} ${t("Saved automatically. Changes apply the next time you generate segments.")}`}
      onChange={(e) => onChange({ split_mode: e.target.value })}>
      <option value="punctuation">{t("Split by punctuation")}</option>
      <option value="manual">{t("One segment per line")}</option>
    </select>
  </div>;
}

/** How the narration is spoken: model, speaking rate, emotion and its strength. Each change saves at once. */
export function VoiceFields({ settings, disabled, onChange }: Props) {
  const { t } = useI18n();
  const emotion = String(settings.emotion || "neutral");
  const model = String(settings.tts_model || "seed-tts-2.0-standard");
  return <div className="step-controls-fields">
    <label className="field"><span>{t("TTS model")}</span>
      <select aria-label={t("TTS model")} value={model} title={model} disabled={disabled}
        onChange={(e) => onChange({ tts_model: e.target.value })}>
        {!["seed-tts-2.0-standard", "seed-tts-2.0-expressive", "seed-tts-3.0"].includes(model) && <option value={model}>{model}</option>}
        <option value="seed-tts-2.0-standard">{t("Standard · seed-tts-2.0-standard")}</option>
        <option value="seed-tts-2.0-expressive">{t("Expressive · seed-tts-2.0-expressive")}</option>
        <option value="seed-tts-3.0">{t("3.0 · seed-tts-3.0")}</option>
      </select>
    </label>
    <NumberSetting label={t("Speaking rate")} value={Number(settings.speech_rate ?? 25)} min={-50} max={100}
      disabled={disabled} onSave={(speech_rate) => onChange({ speech_rate })} />
    <label className="field"><span>{t("Emotion")}</span>
      <select aria-label={t("Emotion")} value={emotion} disabled={disabled}
        onChange={(e) => onChange({ emotion: e.target.value })}>
        {!["neutral", "happy", "sad"].includes(emotion) && <option value={emotion}>{emotion}</option>}
        <option value="neutral">{t("neutral")}</option>
        <option value="happy">{t("happy")}</option>
        <option value="sad">{t("sad")}</option>
      </select>
    </label>
    <NumberSetting label={t("Emotion strength")} value={Number(settings.emotion_scale ?? 5)} min={1} max={5}
      disabled={disabled} onSave={(emotion_scale) => onChange({ emotion_scale })} />
  </div>;
}

export function VoiceControls({ detail, voices, onReference, ...props }: Props & {
  detail: Detail;
  voices?: SavedVoice[];
  onReference: (detail: Detail) => void;
}) {
  const { t } = useI18n();
  const local = props.settings.tts_provider === "voxcpm2";
  return <section className="step-controls voice-controls" aria-label={t("Voice delivery")}>
    <h3>{t("Voice delivery")}</h3>
    <VoiceSource detail={detail} settings={props.settings} disabled={props.disabled} onReference={onReference}
      onChange={(tts_provider) => props.onChange({ tts_provider })}>
      <SavedVoiceSelect value={String(props.settings.voice ?? "")} voices={voices} disabled={props.disabled}
        onChange={(voice) => props.onChange({ voice })} />
    </VoiceSource>
    {!local && <>
      <VoiceFields {...props} />
      <p className="small-muted">{t("Speaking rate: −50 to 100; 0 is normal speed.")} {t("Emotion strength: 1 to 5; higher is more expressive.")}</p>
    </>}
    <p className="small-muted">{t("Saved automatically. Changes apply to new recordings.")}</p>
  </section>;
}
