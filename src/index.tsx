import { useState, useEffect, FC } from "react";
import {
  Field,
  PanelSection,
  PanelSectionRow,
  ButtonItem,
  ToggleField,
  Spinner,
  showModal,
  staticClasses,
} from "@decky/ui";
import { definePlugin } from "@decky/api";
import { FaSun } from "react-icons/fa";
import backend from "./util/backend";

import { PairingModal } from "./components/PairingModal";
import { CredentialsModal } from "./components/CredentialsModal";
import { WebUiModal } from "./components/WebUiModal";
import { LabelWithInfo } from "./components/LabelWithInfo";
import { LOG_TAG } from "./util/constants";

const Content: FC = () => {
  const HEALTH_CHECK_INTERVAL = 5000;

  // State
  const [isSunshineRunning, setIsSunshineRunning] = useState<boolean>(false);
  const [areCredentialsValid, setAreCredentialsValid] = useState<boolean | null>(null);
  // The run state Sunshine is currently transitioning to, or null if no transition is in progress
  const [pendingRunState, setPendingRunState] = useState<boolean | null>(null);
  const [isRestarting, setIsRestarting] = useState<boolean>(false);
  const [sunshineCurrentVersion, setSunshineCurrentVersion] = useState<string | null>(null);
  const [sunshineUpdateAvailable, setSunshineUpdateAvailable] = useState<boolean>(false);
  const [sunshineUpdateVersion, setSunshineUpdateVersion] = useState<string | null>(null);
  const [updateCheckTriggeredManually, setUpdateCheckTriggeredManually] = useState<boolean>(false);
  const [isUpdating, setIsUpdating] = useState<boolean>(false);
  const [isRefreshingVersionInfo, setIsRefreshingVersionInfo] = useState<boolean>(false);
  const [isInitializing, setIsInitializing] = useState<boolean>(true);
  const [credentials, setCredentials] = useState<{username: string, password: string} | null>(null);
  const [isGettingCredentials, setIsGettingCredentials] = useState<boolean>(false);
  const [getCredentialsReturnedValue, setGetCredentialsReturnedValue] = useState<boolean | null>(null);
  const [forceComposition, setForceComposition] = useState<boolean>(false);
  const [showCompositionHelp, setShowCompositionHelp] = useState<boolean>(false);
  const [disableHdr, setDisableHdr] = useState<boolean>(false);
  const [showDisableHdrHelp, setShowHdrDisableHelp] = useState<boolean>(false);

  const updateSunshineState = async () => {
    const isSunshineRunning = await backend.isSunshineRunning();
    const areCredentialsValid = await backend.areCredentialsValid();
    setIsSunshineRunning(isSunshineRunning);
    setAreCredentialsValid(areCredentialsValid);
  };

  useEffect(() => {
    const initialize = async () => {
      await updateSunshineState();
      setIsInitializing(false);
    };

    initialize();
  }, []);

  useEffect(() => {
    refreshVersionInfo();
  }, []);

  useEffect(() => {
    backend.getForceComposition().then(setForceComposition);
  }, []);

  useEffect(() => {
    backend.getDisableHdr().then(setDisableHdr);
  }, []);

  useEffect(() => {
    // Pause the health check while a transition is in progress;
    // toggleSunshine and restartSunshine update the state themselves when
    // they finish. A restart in particular would otherwise be reported as
    // "Stopped" for the moment Sunshine is down.
    if (pendingRunState !== null || isRestarting) {
      return;
    }

    const healthCheck = setInterval(updateSunshineState, HEALTH_CHECK_INTERVAL);

    return () => clearInterval(healthCheck);
  }, [pendingRunState, isRestarting]);

  const toggleSunshine = async () => {
    const shouldRun = !isSunshineRunning;
    setPendingRunState(shouldRun);
    try {
      // The backend call only returns once Sunshine has actually been
      // started/stopped (or the operation failed or timed out)
      const success = shouldRun ? await backend.startSunshine() : await backend.stopSunshine();
      if (!success) {
        console.error(LOG_TAG, `Failed to ${shouldRun ? "start" : "stop"} Sunshine`);
      }
    } catch (error) {
      console.error(LOG_TAG, "Failed to start/stop Sunshine:", error);
    } finally {
      await updateSunshineState();
      setPendingRunState(null);
    }
  };

  // One backend call, not stop-then-start: users who press this while
  // streaming lose the stream with the stop, and a second press would have to
  // happen on a Deck they can no longer see.
  const restartSunshine = async () => {
    setIsRestarting(true);
    try {
      const success = await backend.restartSunshine();
      if (!success) {
        console.error(LOG_TAG, "Failed to restart Sunshine");
      }
    } catch (error) {
      console.error(LOG_TAG, "Failed to restart Sunshine:", error);
    } finally {
      await updateSunshineState();
      setIsRestarting(false);
    }
  };

  const refreshVersionInfo = async () => {
    setIsRefreshingVersionInfo(true);
    try {
      const versionInfo = await backend.getSunshineVersionInfo();
      setSunshineCurrentVersion(versionInfo?.current_version ?? null);
      setSunshineUpdateAvailable(versionInfo?.update_available ?? false);
      setSunshineUpdateVersion(versionInfo?.update_version ?? null);
    } finally {
      setIsRefreshingVersionInfo(false);
    }
  };

  // Show spinner while Sunshine state is being updated or an update is in progress
  const isStartingOrStopping = pendingRunState !== null;
  const isBusy = isInitializing || isStartingOrStopping || isUpdating || isRestarting;
  const statusInfo = (() => {
    if (isInitializing) {
      return { label: "Checking status...", color: "#888888" };
    }
    if (isUpdating) {
      return { label: "Updating...", color: "orange" };
    }
    if (isRestarting) {
      return { label: "Restarting...", color: "orange" };
    }
    if (isStartingOrStopping) {
      return {
        label: pendingRunState ? "Starting..." : "Stopping...",
        color: "orange",
      };
    }
    if (isSunshineRunning) {
      return { label: "Running", color: "#2eaa4f" };
    }
    return { label: "Stopped", color: "#c64040" };
  })();

  return (
    <>
    <PanelSection>
      <PanelSectionRow>
        <div style={{ display: "contents" }}>
          <div
            style={{
              display: "flex",
              alignItems: "center",
              gap: 8,
              fontWeight: 600,
            }}
          >
            <span
              style={{
                width: 10,
                height: 10,
                borderRadius: "50%",
                background: statusInfo.color,
                boxShadow: `0 0 4px ${statusInfo.color}`,
              }}
            />
            <span>Status: {statusInfo.label}</span>
            {isBusy && <Spinner style={{ width: 14, height: 14 }} />}
          </div>
          <ButtonItem
            layout="below"
            bottomSeparator={isSunshineRunning ? "none" : "standard"}
            disabled={isBusy}
            onClick={() => toggleSunshine()}
          >
            {isSunshineRunning ? "Stop Sunshine" : "Start Sunshine"}
          </ButtonItem>
          {/* Only offered while it runs - stopped, the button above is the
              one that does something. */}
          {isSunshineRunning &&
            <ButtonItem
              layout="below"
              disabled={isBusy}
              onClick={() => restartSunshine()}
            >
              Restart Sunshine
            </ButtonItem>
          }
        </div>
      </PanelSectionRow>

      {/* Login Section */}
      { areCredentialsValid === false &&
        <PanelSectionRow>
          <div style={{ display: "contents" }}>
                <span>You need to log into Sunshine</span>
                <ButtonItem
                  layout="below"
                  disabled={!isSunshineRunning || isBusy}
                  onClick={() =>
                    showModal(
                      <CredentialsModal
                        onLogin={async (username: string, password: string) => {
                          try {
                            return await backend.setCredentials(username, password);
                          } catch (error) {
                            console.error(LOG_TAG, "Failed to set credentials:", error);
                            updateSunshineState();
                            return null;
                          }
                        }}
                      />,
                      window
                    )
                  }
                >
                  Login
                </ButtonItem>
              </div>
        </PanelSectionRow>
      }
    </PanelSection>

    <PanelSection title="Streaming">
      {/* Pairing Section */}
      <PanelSectionRow>
        <ButtonItem
            layout="below"
            bottomSeparator="none"
            disabled={!areCredentialsValid || !isSunshineRunning || isBusy}
            onClick={() =>
              showModal(
                <PairingModal
                  loadRequests={() => backend.getPendingPairings()}
                  onCancelRequest={(pairingId: string) => backend.cancelPairing(pairingId)}
                  onPair={async (pairingId: string, pin: string, clientName: string) => {
                    try {
                      const success = await backend.pair(pairingId, pin, clientName);
                    // While testing, sometimes, the Sunshine process stopped when trying
                    // to pair multiple times with a wrong PIN. Thus, it safer to update
                    // the state again for now until we figure out what we are doing wrong
                    // and how to handle this correctly. This only happened one time though,
                    // so it should later be checked if it is actually necessary or helps
                    // at all.
                      updateSunshineState();
                      return success;
                    } catch (error) {
                      console.error(LOG_TAG, "Failed to pair Sunshine:", error);
                      updateSunshineState();
                      return false;
                    }
                  }}
                />,
                window
              )
            }
          >
            Pair Client
          </ButtonItem>
      </PanelSectionRow>

      {/* Streaming fix: force gamescope composition (docked stretched capture) */}
      <PanelSectionRow>
        <ToggleField
          label={<LabelWithInfo title="Fix image when docked" onToggleHelp={() => setShowCompositionHelp(value => !value)} />}
          description={showCompositionHelp
            ? "Fixes the stream being squeezed into part of the screen while docked. Only takes effect while an external display is connected; may slightly increase GPU load then."
            : undefined}
          checked={forceComposition}
          onChange={async (value: boolean) => {
            setForceComposition(value);
            // Show what is stored rather than flipping back blindly: the call
            // can fail after the value was saved, while applying it to a
            // running Sunshine
            if (!(await backend.setForceComposition(value))) {
              setForceComposition(await backend.getForceComposition());
            }
          }}
        />
      </PanelSectionRow>
      <PanelSectionRow>
        <ToggleField
          label={<LabelWithInfo title="Disable HDR" onToggleHelp={() => setShowHdrDisableHelp(value => !value)} />}
          description={showDisableHdrHelp
            ? "Fixes HDR content looking washed out, too bright, or too dark when streaming."
            : undefined}
          checked={disableHdr}
          onChange={async (value: boolean) => {
            setDisableHdr(value);
            if (!(await backend.setDisableHdr(value))) {
              setDisableHdr(await backend.getDisableHdr());
            }
          }}
        />
      </PanelSectionRow>
    </PanelSection>

    <PanelSection title="Sunshine">
      {/* Update Section */}
      <PanelSectionRow>
        <div style={{ display: "contents" }}>
          <Field label="Version" focusable={false} bottomSeparator="none">
            {isRefreshingVersionInfo
              ? <Spinner style={{ width: 14, height: 14 }} />
              : sunshineCurrentVersion || "Unknown"}
          </Field>
          {sunshineUpdateAvailable
            ? <div style={{ display: "contents" }}>
                <Field label="Update available" focusable={false} bottomSeparator="none">
                  <span style={{ color: "orange" }}>
                    {sunshineUpdateVersion ?? "Unknown version"}
                    {sunshineUpdateVersion !== null && sunshineCurrentVersion === sunshineUpdateVersion && " (Rebuild)"}
                  </span>
                </Field>
                <ButtonItem
                  layout="below"
                  disabled={isStartingOrStopping || isUpdating}
                  onClick={async () => {
                    setIsUpdating(true);
                    try {
                      const success = await backend.updateSunshine();
                      if (success) {
                        setSunshineUpdateAvailable(false);
                        setSunshineUpdateVersion(null);
                        setUpdateCheckTriggeredManually(false);
                      }
                      updateSunshineState();
                    } finally {
                      setIsUpdating(false);
                    }
                  }}
                >
                  Update
                </ButtonItem>
              </div>
           : <div style={{ display: "contents" }}>
                {updateCheckTriggeredManually && !isRefreshingVersionInfo && (
                  <Field focusable={false} bottomSeparator="none">Up to date</Field>
                )}
                <ButtonItem
                  layout="below"
                  disabled={isRefreshingVersionInfo}
                  onClick={async () => {
                    setUpdateCheckTriggeredManually(true);
                    await refreshVersionInfo();
                  }}
                >
                  Check for updates
                </ButtonItem>
              </div>
          }
        </div>
      </PanelSectionRow>

    </PanelSection>

    {/* Web UI: its address/QR and its credentials belong together; Steam's
        browser hard-blocks Sunshine's self-signed certificate (net error
        -202, no bypass), so instead of opening the Web UI on the Deck, show
        its address and a QR code for another device. */}
    <PanelSection title="Web UI">
      <PanelSectionRow>
        <ButtonItem
          layout="below"
          bottomSeparator="none"
          disabled={!isSunshineRunning || isBusy}
          onClick={() => showModal(<WebUiModal />, window)}
        >
          Show Web UI address
        </ButtonItem>
      </PanelSectionRow>

      {/* Credentials Section */}
      <PanelSectionRow>
        <div style={{ display: "contents" }}>
            {credentials == null
              ? <ButtonItem
                  layout="below"
                  bottomSeparator="none"
                  disabled={isInitializing || isGettingCredentials}
                  onClick={async () => {
                    setIsGettingCredentials(true);
                    setGetCredentialsReturnedValue(null);
                    try {
                      const credentials = await backend.getCredentials();
                      setCredentials(credentials);
                      setGetCredentialsReturnedValue(credentials != null);
                    } finally {
                      setIsGettingCredentials(false);
                    }
                  }}
                >
                  Show credentials
                </ButtonItem>
              : <ButtonItem
                  layout="below"
                  bottomSeparator="none"
                  onClick={() => {
                    setCredentials(null);
                    setGetCredentialsReturnedValue(null);
                  }}
                >
                  Hide credentials
                </ButtonItem>
            }
            {isGettingCredentials
              ? <Field label="Credentials" focusable={false} bottomSeparator="none">
                  <Spinner style={{ width: 14, height: 14 }} />
                </Field>
              : getCredentialsReturnedValue === false
                  ? <Field label="Credentials" focusable={false} bottomSeparator="none">
                      <span style={{ color: 'red' }}>None stored</span>
                    </Field>
                  : credentials &&
                  <>
                    <Field label="Username" focusable={false} bottomSeparator="none">{credentials.username}</Field>
                    <Field label="Password" focusable={false} bottomSeparator="none">{credentials.password}</Field>
                  </>
            }
          </div>
      </PanelSectionRow>
    </PanelSection>
    </>
  );
};

export default definePlugin(() => {
  return {
    name: "Decky Sunshine",
    titleView: <div className={staticClasses.Title}>Decky Sunshine</div>,
    content: <Content />,
    icon: <FaSun />,
  };
});
