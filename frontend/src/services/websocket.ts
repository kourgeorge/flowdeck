import { clearStoredAuth, getStoredToken } from './authApi';

// The backend closes with 4001 when the ?token= is missing, invalid, expired, for a
// deleted user, or older than a password change. Retrying with the same token can
// never succeed, so stop reconnecting; if a stored token was refused, treat it like
// any other expired login.
const AUTH_REJECTED_CLOSE_CODE = 4001;
export const SESSION_EXPIRED_MESSAGE = 'Your session has expired. Please sign in again.';

let signingOut = false;

// AuthContext signs the user out when a stored token fails validation by clearing the
// stored login and resetting its in-memory user. This module cannot reach that React
// state, and the analysis panel (the only user of this client) has no handler for an
// auth failure, so tell the user and reload: on reload AuthContext finds no stored
// token and shows the signed-out app, the same end state as its own expired-login path.
// The flag stops several sockets that are refused at once from alerting more than once.
function signOutExpiredSession(): void {
  if (signingOut) return;
  signingOut = true;
  clearStoredAuth();
  window.alert(SESSION_EXPIRED_MESSAGE);
  window.location.reload();
}

export class WebSocketClient {
  private ws: WebSocket | null = null;
  private url: string;
  private sentToken: boolean;
  private reconnectAttempts = 0;
  private maxReconnectAttempts = 5;
  private reconnectDelay = 1000;
  private manuallyClosed = false;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private listeners: Map<string, Set<(data: any) => void>> = new Map();

  constructor(analysisRunId: number) {
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    // In dev, use current host so Vite proxy forwards /ws to backend; otherwise use VITE_WS_URL or 8002
    const host = import.meta.env.VITE_WS_URL
      || (import.meta.env.DEV ? window.location.host : window.location.host.replace('3003', '8002'));
    const token = getStoredToken();
    this.sentToken = Boolean(token);
    const tokenParam = token ? `?token=${encodeURIComponent(token)}` : '';
    this.url = `${protocol}//${host}/ws/analyses/${analysisRunId}${tokenParam}`;
  }

  connect(): void {
    try {
      this.manuallyClosed = false;
      this.ws = new WebSocket(this.url);

      this.ws.onopen = () => {
        console.log('WebSocket connected');
        this.reconnectAttempts = 0;
        // Request current status immediately on connect/reconnect
        this.send('get_status');
        this.emit('open', {});
      };

      this.ws.onmessage = (event) => {
        try {
          const data = JSON.parse(event.data);
          this.emit(data.type || 'message', data);
        } catch (error) {
          console.error('Error parsing WebSocket message:', error);
        }
      };

      this.ws.onerror = (error) => {
        console.error('WebSocket error:', error);
        this.emit('error', { error });
      };

      this.ws.onclose = (event: CloseEvent) => {
        console.log('WebSocket closed');
        if (event.code === AUTH_REJECTED_CLOSE_CODE) {
          console.warn('WebSocket auth rejected:', event.reason);
          this.manuallyClosed = true;
          // Guests may open this socket on public ticker pages (no token is sent, so the
          // server refuses with "Missing authentication token"). There is no session to
          // expire, and reloading would just reopen the socket and loop while the run
          // lasts, so stop quietly. Only a stored token that was refused means sign out.
          if (!this.sentToken) {
            this.emit('close', { code: event.code, reason: event.reason });
            return;
          }
          this.emit('auth_expired', { message: SESSION_EXPIRED_MESSAGE, reason: event.reason });
          this.emit('close', { code: event.code, reason: event.reason });
          signOutExpiredSession();
          return;
        }
        this.emit('close', { code: event.code, reason: event.reason });
        if (!this.manuallyClosed) {
          this.reconnect();
        }
      };
    } catch (error) {
      console.error('Error creating WebSocket:', error);
      this.reconnect();
    }
  }

  private reconnect(): void {
    if (this.reconnectAttempts < this.maxReconnectAttempts) {
      this.reconnectAttempts++;
      this.reconnectTimer = setTimeout(() => {
        this.reconnectTimer = null;
        if (this.manuallyClosed) return;
        console.log(`Reconnecting... (attempt ${this.reconnectAttempts})`);
        this.connect();
      }, this.reconnectDelay * this.reconnectAttempts);
    }
  }

  on(event: string, callback: (data: any) => void): void {
    if (!this.listeners.has(event)) {
      this.listeners.set(event, new Set());
    }
    this.listeners.get(event)!.add(callback);
  }

  off(event: string, callback: (data: any) => void): void {
    const callbacks = this.listeners.get(event);
    if (callbacks) {
      callbacks.delete(callback);
    }
  }

  private emit(event: string, data: any): void {
    const callbacks = this.listeners.get(event);
    if (callbacks) {
      callbacks.forEach(callback => callback(data));
    }
  }

  send(data: any): void {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      if (typeof data === 'string') {
        this.ws.send(data);
      } else {
        this.ws.send(JSON.stringify(data));
      }
    }
  }

  isConnected(): boolean {
    return this.ws?.readyState === WebSocket.OPEN;
  }

  disconnect(): void {
    this.manuallyClosed = true;
    if (this.reconnectTimer !== null) clearTimeout(this.reconnectTimer);
    this.reconnectTimer = null;
    if (this.ws) {
      this.ws.close();
      this.ws = null;
    }
    this.listeners.clear();
  }
}
