"use client";

import { useEffect } from "react";
import { ConnectClient, setActiveConnectClient } from "@/lib/connect-client";

export default function ConnectClientLifecycle() {
  useEffect(() => {
    const client = new ConnectClient();
    setActiveConnectClient(client);
    void client.start();
    return () => {
      client.stop();
      setActiveConnectClient(null);
    };
  }, []);

  return null;
}
