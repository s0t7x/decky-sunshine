import { call } from "@decky/api";
import type { PendingPairing, SunshineVersionInfo, WebUiInfo } from './types';
import { LOG_TAG } from "./constants";

class Backend {
    public getPendingPairings = async (): Promise<PendingPairing[] | null> => {
        const result = await this.call<[], PendingPairing[] | null>("get_pending_pairings");
        return result;
    };

    public pair = async (pairingId: string, pin: string, clientName: string): Promise<boolean> => {
        const result = await this.call<[pairingId: string, pin: string, clientName: string], boolean>(
            "pair",
            pairingId,
            pin,
            clientName
        );
        return result === true;
    };

    public cancelPairing = async (pairingId: string): Promise<boolean> => {
        const result = await this.call<[pairingId: string], boolean>("cancel_pairing", pairingId);
        return result === true;
    };

    public isSunshineRunning = async (): Promise<boolean> => {
        const result = await this.call<[], boolean>("is_sunshine_running");
        return result === true;
    }

    public areCredentialsValid = async (): Promise<boolean | null> => {
        const result = await this.call<[], boolean | null>("are_credentials_valid");
        return result;
    }

    public setCredentials = async (username: string, password: string): Promise<boolean | null> => {
        const result = await this.call<[username: string, password: string], boolean | null>(
            "set_credentials",
            username,
            password
        );
        return result;
    }

    public getCredentials = async (): Promise<{username: string, password: string} | null> => {
        const result = await this.call<[], {username: string, password: string} | null>("get_credentials");
        return result;
    }

    public startSunshine = async () : Promise<boolean> => {
        console.log(LOG_TAG, "should start")
        const result = await this.call<[], boolean>("start_sunshine");
        return result === true;
    }

    public stopSunshine = async () : Promise<boolean> => {
        console.log(LOG_TAG, "should stop")
        const result = await this.call<[], boolean>("stop_sunshine");
        return result === true;
    }

    public restartSunshine = async () : Promise<boolean> => {
        console.log(LOG_TAG, "should restart")
        const result = await this.call<[], boolean>("restart_sunshine");
        return result === true;
    }

    public getSunshineVersionInfo = async (): Promise<SunshineVersionInfo | null> => {
        const result = await this.call<[], SunshineVersionInfo | null>("get_sunshine_version_info");
        return result;
    }

    public updateSunshine = async (): Promise<boolean> => {
        const result = await this.call<[], boolean>("update_sunshine");
        return result === true;
    }

    public getWebUiInfo = async (): Promise<WebUiInfo | null> => {
        const result = await this.call<[], WebUiInfo>("get_web_ui_info");
        return result;
    }

    public getForceComposition = async (): Promise<boolean> => {
        const result = await this.call<[], boolean>("get_force_composition");
        return result === true;
    }

    // Whether the backend stored the value. It answers with the value itself,
    // so `=== true` would report every switch-off as a failure.
    public setForceComposition = async (enabled: boolean): Promise<boolean> => {
        const result = await this.call<[enabled: boolean], boolean>("set_force_composition", enabled);
        return result === enabled;
    }

    public getDisableHdr = async (): Promise<boolean> => {
        const result = await this.call<[], boolean>("get_disable_hdr");
        return result === true;
    }

    public setDisableHdr = async (enabled: boolean): Promise<boolean> => {
        const result = await this.call<[enabled: boolean], boolean>("set_disable_hdr", enabled);
        return result === enabled;
    }

    // Preserves the pre-@decky/api error contract: a failed backend call is
    // logged and mapped to null instead of throwing, so callers can keep
    // treating null/false as "failed".
    private async call<Args extends any[], TRes>(method: string, ...args: Args): Promise<TRes | null> {
        try {
            return await call<Args, TRes>(method, ...args);
        } catch (error) {
            console.error(LOG_TAG, `Backend method ${method} failed`, error);
            return null;
        }
    }
}
const backend = new Backend()
export default backend
