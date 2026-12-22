export class CabinetStream {
  constructor(onFrame, onStatus) {
    this.onFrame = onFrame;
    this.onStatus = onStatus;
    this.socket = null;
    this.retry = null;
    this.closed = false;
  }
  connect(resident = "moss") {
    this.resident = resident;
    this.closed = false;
    const scheme = location.protocol === "https:" ? "wss:" : "ws:";
    const socket = (this.socket = new WebSocket(
      `${scheme}//${location.host}/arcade/api/live/${encodeURIComponent(resident)}`,
    ));
    socket.binaryType = "arraybuffer";
    socket.onopen = () => this.onStatus("connected");
    socket.onmessage = (event) => {
      try {
        const data = event.data;
        if (
          !(data instanceof ArrayBuffer) ||
          data.byteLength < 5 ||
          data.byteLength > 262144
        )
          return;
        const size = new DataView(data).getUint32(0);
        if (size > 2048 || size + 4 >= data.byteLength) return;
        const meta = JSON.parse(
          new TextDecoder().decode(new Uint8Array(data, 4, size)),
        );
        if (!["running", "committed", "recovered"].includes(meta.phase)) return;
        this.onFrame(
          meta,
          new Blob([data.slice(4 + size)], { type: "image/png" }),
        );
      } catch {
        this.onStatus("invalid frame");
      }
    };
    socket.onclose = () => {
      if (this.socket !== socket) return;
      this.onStatus("disconnected");
      if (!this.closed)
        this.retry = setTimeout(() => this.connect(this.resident), 2000);
    };
    socket.onerror = () => socket.close();
  }
  close() {
    this.closed = true;
    clearTimeout(this.retry);
    this.socket?.close();
  }
}
