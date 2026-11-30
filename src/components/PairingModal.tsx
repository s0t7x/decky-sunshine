import { ChangeEvent, FC } from 'react'
import { DialogButton, Dropdown, TextField, ModalRoot, Field } from "@decky/ui";
import { playSound } from "../util/util";
import { useEffect, useRef, useState } from "react";
import type { PendingPairing } from "../util/types";
import { DialogButtonRow } from "./DialogButtonRow";

// How often the open requests are read again, so one the user starts on the
// client after opening the dialog shows up by itself
const POLL_INTERVAL_MS = 2000;

export const PairingModal: FC<{
    closeModal?: () => void;
    loadRequests: () => Promise<PendingPairing[] | null>;
    onPair: (pairingId: string, pin: string, clientName: string) => Promise<boolean>;
    onCancelRequest: (pairingId: string) => Promise<boolean>;
}> = ({
        closeModal,
        loadRequests,
        onPair,
        onCancelRequest,
      }) => {
    const [pin, setPin] = useState("");
    const [clientName, setClientName] = useState("");
    // undefined until Sunshine answered, null if it could not be asked
    const [requests, setRequests] = useState<PendingPairing[] | null | undefined>(undefined);
    const [chosenId, setChosenId] = useState<string | null>(null);
    const [wasPairingSuccessful, setWasPairingSuccessful ] = useState<boolean | null>(null);
    const [isWaitingForResponse, setIsWaitingForResponse ] = useState(false);

    // A ref, not state: the interval keeps the reloadRequests of the first render
    const isPairing = useRef(false);

    const reloadRequests = async () => {
      // Sunshine's web server takes no other connection while it holds the
      // PIN request open, so a read now would only fail
      if (isPairing.current) {
        return;
      }
      setRequests(await loadRequests());
    };

    useEffect(() => {
      reloadRequests();
      const interval = setInterval(reloadRequests, POLL_INTERVAL_MS);
      return () => clearInterval(interval);
    }, []);

    // Sunshine lists the oldest first; the newest is the one the user most
    // likely just started, so it is the default
    const selected = requests?.find((r) => r.id === chosenId) ?? requests?.[requests.length - 1];

    const tryPair = async () => {
      playSound("https://steamloopback.host/sounds/deck_ui_side_menu_fly_in.wav");
      setIsWaitingForResponse(true)
      isPairing.current = true;
      const success = await onPair(selected!.id, pin, clientName);
      isPairing.current = false;
      if (success){
        closeModal?.()
      }
      setIsWaitingForResponse(false);
      setWasPairingSuccessful(success);
      // Sunshine drops the request after any attempt
      reloadRequests();
    }

    const cancelRequest = async () => {
      await onCancelRequest(selected!.id);
      reloadRequests();
    }

    const handlePINChange = (e: ChangeEvent<HTMLInputElement>) => {
      if (/^\d{0,4}$/.test(e.currentTarget.value)) {
        setWasPairingSuccessful(null);
        setPin(e.currentTarget.value);
      }
    }

    return (
      <ModalRoot onCancel={closeModal}>
        {selected &&
          <>
            <Field label="Pairing request">
              <Dropdown
                rgOptions={[...requests!].reverse().map((r) => ({ data: r.id, label: `${r.name} (${r.address})` }))}
                selectedOption={selected.id}
                onChange={(option) => setChosenId(option.data)}
              />
            </Field>
            {/* Frees a client that gave up: Sunshine refuses it a new request while this one is open */}
            {/* A row of its own, or a disabled button cannot be told from the background */}
            <Field focusable={false} bottomSeparator="none">
              <DialogButton onClick={() => cancelRequest()} disabled={ isWaitingForResponse }>
                Delete request
              </DialogButton>
            </Field>
          </>
        }
        {requests?.length === 0 &&
          <span>No pairing request yet. Start pairing on the client (e.g. in Moonlight); it shows up here.</span>}
        {requests === null && <span style={{ color: 'red' }}>Could not read the pairing requests from Sunshine.</span>}
        <Field label="Client name">
          <TextField
            value={clientName}
            style={{ width: '25em' }}
            description="A name for the client / device you want to pair"
            bShowClearAction={clientName.length > 0}
            onChange={(e) => setClientName(e.target.value)}
          />
        </Field>
        <Field label="PIN">
          <TextField
            value={pin}
            style={{ width: '25em' }}
            description="The PIN as shown on the client / device you want to pair (4 digits)"
            bShowClearAction={pin.length > 0}
            mustBeNumeric={true}
            onChange={handlePINChange} />
        </Field>
        {isWaitingForResponse && <span>Waiting for response...</span>}
        {wasPairingSuccessful === false &&
          <span style={{ color: 'red' }}>Pairing failed. Start pairing on the client again and enter its new PIN.</span>}
        <DialogButtonRow>
          <DialogButton onClick={() => { closeModal?.(); }}>Cancel</DialogButton>
          <DialogButton onClick={() => tryPair()} disabled={ !selected || pin.length < 4 || clientName.length < 1 || isWaitingForResponse == true }>
            Pair
          </DialogButton>
        </DialogButtonRow>
      </ModalRoot>
    );
};
