"use client";

import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
} from "react";
import { API_BASE_URL, apiFetch } from "./api";
import { applyRealtimeEvent, persistAuthSession, restoreAuthSession } from "./sessionState";
import type { AuthSession, RealtimeEventPayload } from "./types";

interface AuthContextValue {
  session: AuthSession | null;
  ready: boolean;
  setSession: (session: AuthSession | null) => void;
  logout: () => void;
  realtimeConnected: boolean;
  eventSeq: number;
  events: RealtimeEventPayload[];
}

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [session, setSessionState] = useState<AuthSession | null>(null);
  const [ready, setReady] = useState(false);
  const [realtimeConnected, setRealtimeConnected] = useState(false);
  const [eventSeq, setEventSeq] = useState(0);
  const [events, setEvents] = useState<RealtimeEventPayload[]>([]);

  useEffect(() => {
    const restored = restoreAuthSession();
    setSessionState(restored);
    setReady(true);
  }, []);

  const setSession = useCallback((next: AuthSession | null) => {
    setSessionState(next);
    persistAuthSession(next);
  }, []);

  const logout = useCallback(() => {
    setSessionState(null);
    persistAuthSession(null);
    setRealtimeConnected(false);
  }, []);

  useEffect(() => {
    if (!session?.accessToken) {
      setRealtimeConnected(false);
      return;
    }

    let cancelled = false;
    let source: EventSource | null = null;
    let retry: ReturnType<typeof setTimeout> | undefined;

    const connect = async () => {
      try {
        const res = await apiFetch<{ ticket: string; expires_in: number }>("/realtime/ticket", {
          method: "POST",
          token: session.accessToken,
        });
        if (cancelled) return;
        const streamUrl = `${API_BASE_URL}/events/stream?ticket=${encodeURIComponent(res.ticket)}`;
        source = new EventSource(streamUrl);
        source.onopen = () => {
          if (!cancelled) setRealtimeConnected(true);
        };
        source.onerror = () => {
          if (cancelled) return;
          setRealtimeConnected(false);
          // A stream ticket works once, so the browser's own reconnect is refused. Get a new one.
          source?.close();
          clearTimeout(retry);
          retry = setTimeout(() => void connect(), 5000);
        };
        source.onmessage = (msg) => {
          if (cancelled || !msg.data) return;
          try {
            const payload = JSON.parse(msg.data) as RealtimeEventPayload;
            if (payload && typeof payload.event_id === "string") {
              if (seenEventIds.has(payload.event_id)) return;
              seenEventIds.add(payload.event_id);
              if (seenEventIds.size > 200) {
                const oldest = seenEventIds.values().next().value;
                if (typeof oldest === "string") seenEventIds.delete(oldest);
              }
              setEvents((prev) => applyRealtimeEvent(prev, 0, payload, 25).events);
              setEventSeq((prevSeq) =>
                Math.max(prevSeq + 1, typeof payload.sequence === "number" ? payload.sequence : 1),
              );
            }
          } catch {
            // Ignore non-JSON keepalive frames
          }
        };
      } catch {
        if (!cancelled) setRealtimeConnected(false);
      }
    };

    const seenEventIds = new Set<string>();
    let hiddenSinceMs: number | null = null;
    const onVisibility = () => {
      if (document.visibilityState === "hidden") {
        hiddenSinceMs = Date.now();
        return;
      }
      if (hiddenSinceMs !== null && Date.now() - hiddenSinceMs > 5000) {
        setEventSeq((prevSeq) => prevSeq + 1);
      }
      hiddenSinceMs = null;
    };
    document.addEventListener("visibilitychange", onVisibility);

    void connect();

    return () => {
      cancelled = true;
      document.removeEventListener("visibilitychange", onVisibility);
      clearTimeout(retry);
      source?.close();
    };
  }, [session?.accessToken]);

  const value = useMemo<AuthContextValue>(
    () => ({
      session,
      ready,
      setSession,
      logout,
      realtimeConnected,
      eventSeq,
      events,
    }),
    [session, ready, setSession, logout, realtimeConnected, eventSeq, events],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error("useAuth must be used within an AuthProvider");
  }
  return ctx;
}

