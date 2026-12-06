"use client";

import { useEffect } from "react";
import { ConnectClient, setActiveConnectClient, useConnectState } from "@/lib/connect-client";
import { useLanguage } from "@/lib/i18n";

export default function ConnectDeviceSelector() {
  const state = useConnectState();
  const { t } = useLanguage();

  useEffect(() => {
    const client = new ConnectClient();
    setActiveConnectClient(client);
    void client.start();
    return () => {
      client.stop();
      setActiveConnectClient(null);
    };
  }, []);

  const connectionLabel = state.status === "connected"
    ? t("Connected")
    : state.status === "connecting"
      ? t("Connecting")
      : state.status === "reconnecting"
        ? t("Reconnecting")
        : state.lastError === "connect_disabled"
          ? t("Disabled")
          : state.lastError
            ? t("Unavailable")
            : t("Checking");
  const statusLabel = state.status === "connected"
    ? !state.helloReceived
      ? t("Waiting for server")
      : state.ownerDeviceId && state.trackId
        ? t(state.ownerDeviceId === state.deviceId ? "Sharing playback" : "Remote player ready")
        : connectionLabel
    : connectionLabel;
  const ticketLabel = state.ticketStatus === "issued"
    ? `HTTP ${state.ticketHttpStatus ?? 200}`
    : state.ticketStatus === "error"
      ? state.ticketHttpStatus === null ? t("Network error") : `HTTP ${state.ticketHttpStatus}`
      : t(state.ticketStatus === "requesting" ? "Requesting" : "Not requested");
  const claimLabel = t({
    not_sent: "Not sent",
    pending: "Pending",
    accepted: "Accepted",
    rejected: "Rejected",
    unconfirmed: "No acknowledgement",
  }[state.claimStatus]);
  const ownerDevice = state.devices.find((device) => device.device_id === state.ownerDeviceId);
  const ownerLabel = !state.ownerDeviceId
    ? t("No owner")
    : state.ownerDeviceId === state.deviceId
      ? t("This device")
      : ownerDevice
        ? t(ownerDevice.device_type === "phone" ? "Phone" : ownerDevice.device_type === "tablet" ? "Tablet" : "Computer")
        : t("Another device");

  return (
    <details
      className="connect-status-control"
      data-status={state.status}
      data-enabled={state.enabled}
      data-error={Boolean(state.lastError && state.lastError !== "connect_disabled")}
    >
      <summary className="connect-status-trigger" aria-label={`${t("Connect status")}: ${statusLabel}`}>
        <span className="connect-status-dot" aria-hidden="true" />
        <span>{statusLabel}</span>
      </summary>
      <div className="connect-status-panel">
        <strong>{t("Connect status")}</strong>
        <dl>
          <div><dt>{t("Connection")}</dt><dd>{connectionLabel}</dd></div>
          <div><dt>{t("Ticket request")}</dt><dd>{ticketLabel}</dd></div>
          <div><dt>{t("Server hello")}</dt><dd>{t(state.helloReceived ? "Received" : "Not received")}</dd></div>
          <div><dt>{t("Playback claim")}</dt><dd>{claimLabel}</dd></div>
          <div><dt>{t("Remote state")}</dt><dd>{t(state.ownerDeviceId && state.trackId ? "Track received" : "No track state")}</dd></div>
          <div><dt>{t("Playback owner")}</dt><dd>{ownerLabel}</dd></div>
        </dl>
        {state.lastError ? <p className="connect-status-error"><span>{t("Last issue")}</span><code>{state.lastError}</code></p> : null}
      </div>
    </details>
  );
}
