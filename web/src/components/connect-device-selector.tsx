"use client";

import { useEffect, useRef, useState } from "react";
import { ArrowLeftRight, ChevronDown, Laptop, Monitor, Pause, Play, Smartphone, Tablet, SkipBack, SkipForward } from "lucide-react";
import { ConnectClient, type ConnectState } from "@/lib/connect-client";
import { useLanguage } from "@/lib/i18n";

const INITIAL: ConnectState = {
  enabled: false, status: "disabled", deviceId: null, devices: [], ownerDeviceId: null,
  revision: 0, playing: false, positionSeconds: 0, trackId: null,
};

function DeviceIcon({ type }: { type: string }) {
  if (type === "phone") return <Smartphone aria-hidden="true" />;
  if (type === "tablet") return <Tablet aria-hidden="true" />;
  return <Laptop aria-hidden="true" />;
}

export default function ConnectDeviceSelector() {
  const { t } = useLanguage();
  const clientRef = useRef<ConnectClient | null>(null);
  const [state, setState] = useState(INITIAL);
  const [open, setOpen] = useState(false);
  const [seekDraft, setSeekDraft] = useState(0);

  useEffect(() => {
    const client = new ConnectClient();
    clientRef.current = client;
    const unsubscribe = client.subscribe(setState);
    void client.start();
    return () => {
      unsubscribe();
      client.stop();
      if (clientRef.current === client) clientRef.current = null;
    };
  }, []);

  if (!state.enabled) return null;
  const owner = state.devices.find((device) => device.device_id === state.ownerDeviceId && device.connected);
  const statusLabel = state.status === "connected"
    ? t("Connected")
    : state.status === "reconnecting"
      ? t("Reconnecting")
      : t("Connecting");

  return (
    <div className="connect-device-control">
      <button
        className={`icon-btn connect-device-trigger${open ? " on" : ""}`}
        type="button"
        aria-label={t("Connect devices")}
        title={`${t("Connect devices")} · ${statusLabel}`}
        aria-expanded={open}
        aria-haspopup="dialog"
        onClick={() => setOpen((value) => !value)}
      >
        <Monitor aria-hidden="true" />
      </button>
      {open ? (
        <section className="connect-device-popover" role="dialog" aria-label={t("Connect devices")}>
          <header>
            <div><strong>{t("Connect devices")}</strong><small>{statusLabel}</small></div>
            <button className="icon-btn" type="button" aria-label={t("Close")} onClick={() => setOpen(false)}><ChevronDown aria-hidden="true" /></button>
          </header>
          <div className="connect-device-list">
            {state.devices.map((device) => {
              const isLocal = device.device_id === state.deviceId;
              const ownsPlayback = device.device_id === state.ownerDeviceId;
              return (
                <div className="connect-device-row" key={device.device_id}>
                  <DeviceIcon type={device.device_type} />
                  <span className="connect-device-name">
                    <strong>{isLocal ? t("This device") : t(device.device_type === "phone" ? "Phone" : device.device_type === "tablet" ? "Tablet" : "Computer")}</strong>
                    <small>{ownsPlayback ? t("Playing here") : device.connected ? t("Connected") : t("Offline")}</small>
                  </span>
                  {ownsPlayback && !isLocal ? (
                    <div className="connect-remote-controls" aria-label={t("Remote playback")}>
                      <button type="button" aria-label={t("Previous track")} title={t("Previous track")} onClick={() => clientRef.current?.sendCommand("previous", device.device_id)}><SkipBack aria-hidden="true" /></button>
                      <button type="button" aria-label={t(state.playing ? "Pause" : "Play")} title={t(state.playing ? "Pause" : "Play")} onClick={() => clientRef.current?.sendCommand(state.playing ? "pause" : "play", device.device_id)}>
                        {state.playing ? <Pause aria-hidden="true" /> : <Play aria-hidden="true" />}
                      </button>
                      <button type="button" aria-label={t("Next track")} title={t("Next track")} onClick={() => clientRef.current?.sendCommand("next", device.device_id)}><SkipForward aria-hidden="true" /></button>
                    </div>
                  ) : null}
                  {device.connected && !ownsPlayback && state.ownerDeviceId ? (
                    <button className="connect-transfer" type="button" onClick={() => clientRef.current?.transferTo(device.device_id)}>
                      <ArrowLeftRight aria-hidden="true" />{t("Play here")}
                    </button>
                  ) : null}
                </div>
              );
            })}
            {!state.devices.length ? <p className="connect-empty">{t("No other devices connected")}</p> : null}
          </div>
          {owner && state.trackId ? (
            <label className="connect-seek-control">
              <span>{t("Remote playback")}</span>
              <input
                type="range"
                min={0}
                max={Math.max(1, Math.ceil(Math.max(state.positionSeconds, seekDraft, 1) + 30))}
                value={Math.min(seekDraft || state.positionSeconds, Math.max(1, Math.ceil(state.positionSeconds + 30)))}
                aria-label={t("Seek")}
                onChange={(event) => setSeekDraft(Number(event.currentTarget.value))}
                onPointerUp={() => {
                  clientRef.current?.sendCommand("seek", owner.device_id, seekDraft);
                  setSeekDraft(0);
                }}
                onKeyUp={() => {
                  clientRef.current?.sendCommand("seek", owner.device_id, seekDraft);
                  setSeekDraft(0);
                }}
                onBlur={() => setSeekDraft(0)}
              />
            </label>
          ) : null}
        </section>
      ) : null}
    </div>
  );
}
