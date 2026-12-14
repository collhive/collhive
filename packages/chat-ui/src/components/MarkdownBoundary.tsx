import { Component, type ReactNode } from "react";

interface Props {
  /** The raw answer: what is shown, as plain text, if drawing it throws. */
  text: string;
  children: ReactNode;
}

interface State {
  failedText: string | null;
}

/**
 * Catches anything the Markdown renderer throws and shows the raw answer as
 * plain text instead, so a rendering bug can never take the chat down. A changed text tries again.
 */
export default class MarkdownBoundary extends Component<Props, State> {
  state: State = { failedText: null };

  static getDerivedStateFromError(): Partial<State> {
    return { failedText: "" };
  }

  componentDidCatch() {
    // The text that failed is recorded on the first render after the error.
    this.setState({ failedText: this.props.text });
  }

  render() {
    const { failedText } = this.state;
    if (failedText !== null && (failedText === "" || failedText === this.props.text)) {
      return <div style={{ whiteSpace: "pre-wrap" }}>{this.props.text}</div>;
    }
    return this.props.children;
  }
}
