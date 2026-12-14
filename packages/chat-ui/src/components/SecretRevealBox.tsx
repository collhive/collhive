import type { TurnSecret } from "@collhive/chat-core";
import { SECRET_FOOTNOTE, SECRET_UNAVAILABLE_TEXT } from "@collhive/chat-core";
import SecretRevealItem from "./SecretRevealItem";

interface Props {
  secrets: TurnSecret[];
  /** A box was here and its secrets are gone (dismissed, or past their 24 hours). */
  unavailable: boolean;
  onReveal: (secretId: string) => Promise<string>;
  onDismiss: (secretId: string) => Promise<void>;
}

/**
 * The reveal box at the end of an answer: the secrets a tool minted for the
 * employee - a new webhook automation's trigger secret and signing secret - which the model
 * never saw and the answer text does not hold. Each item shows its label and the value
 * masked, with Reveal / Copy / Dismiss (`SecretRevealItem`), then "Shown once. Disappears in
 * 24 h.". Once nothing is left it reads "Secret no longer available - rotate it on the
 * Automations screen." (also after a reload of such an answer).
 */
export default function SecretRevealBox({ secrets, unavailable, onReveal, onDismiss }: Props) {
  if (secrets.length === 0 && !unavailable) return null;
  if (secrets.length === 0) {
    return (
      <div
        data-testid="secret-reveal-unavailable"
        style={{
          marginTop: 8,
          fontSize: 12,
          fontStyle: "italic",
          color: "var(--color-text-secondary)",
        }}
      >
        {SECRET_UNAVAILABLE_TEXT}
      </div>
    );
  }
  return (
    <section
      data-testid="secret-reveal-box"
      aria-label="Secrets for you"
      style={{
        margin: "10px 0 4px",
        padding: "4px 12px 10px",
        border: "1px solid var(--color-border-accent)",
        background: "color-mix(in srgb, var(--color-warm-authority) 6%, transparent)",
        fontSize: 13,
        color: "var(--color-text-primary)",
      }}
    >
      {secrets.map((secret) => (
        <SecretRevealItem
          key={secret.id}
          secret={secret}
          onReveal={onReveal}
          onDismiss={onDismiss}
        />
      ))}
      <div style={{ fontSize: 11, color: "var(--color-text-secondary)", marginTop: 8 }}>
        {SECRET_FOOTNOTE}
      </div>
    </section>
  );
}
