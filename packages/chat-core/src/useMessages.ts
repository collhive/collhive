import { useState } from "react";
import type { SystemNote, Turn } from "./types";

export function useMessages() {
  const [turns, setTurns] = useState<Turn[]>([]);
  const [systemNotes, setSystemNotes] = useState<SystemNote[]>([]);
  return { turns, setTurns, systemNotes, setSystemNotes };
}
