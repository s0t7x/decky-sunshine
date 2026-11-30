/**
 * Tests for the pairing dialog.
 *
 * Since Sunshine 2026.914 a client that starts pairing opens a request on the
 * Deck, and the PIN has to go to that request. The dialog lists the open
 * requests while it is open - the user usually starts pairing on the client
 * after opening it - and a PIN is good for one attempt: whatever goes wrong,
 * Sunshine drops the request and the client has to start over. So the dialog
 * has to be strict about what it sends and honest about what came back - a
 * silent failure here reads as "the Deck is broken" rather than "start again".
 */
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { PairingModal } from "../../src/components/PairingModal";
import type { PendingPairing } from "../../src/util/types";
import { resetStubs, textFieldProps } from "./stubs/decky-ui";
import { playedSounds } from "./sounds";

/** jsdom has no media stack; the dialog plays a sound on submit. */
let played: string[];

beforeEach(() => {
  resetStubs();
  played = playedSounds();
});

afterEach(() => {
  vi.useRealTimers();
});

// Sunshine lists the oldest request first
const LAPTOP: PendingPairing = { id: "aaaa", name: "roth", address: "192.168.1.29" };
const PHONE: PendingPairing = { id: "bbbb", name: "roth", address: "192.168.1.40" };

type Props = Partial<Parameters<typeof PairingModal>[0]>;

function open(props: Props = {}) {
  return render(<PairingModal
    loadRequests={async () => [LAPTOP]}
    onPair={async () => true}
    onCancelRequest={async () => true}
    {...props} />);
}

const pairButton = () => screen.getByRole("button", { name: "Pair" }) as HTMLButtonElement;
const deleteButton = () => screen.getByRole("button", { name: "Delete request" }) as HTMLButtonElement;
const field = (label: string) => screen.getByLabelText(label);
const requestList = () => field("Pairing request") as HTMLSelectElement;

function fill(pin: string, clientName = "Living Room TV") {
  fireEvent.change(field("Client name"), { target: { value: clientName } });
  fireEvent.change(field("PIN"), { target: { value: pin } });
}

/** Fill in and submit once the dialog has found a request to pair. */
async function submit(pin = "1234", clientName = "Living Room TV") {
  fill(pin, clientName);
  await waitFor(() => expect(pairButton().disabled).toBe(false));
  fireEvent.click(pairButton());
}

describe("the open requests", () => {
  it("lists them newest first, by name and address", async () => {
    // Moonlight sends the same name for every device, so the address is what
    // tells two of them apart
    open({ loadRequests: async () => [LAPTOP, PHONE] });

    await waitFor(() => expect([...requestList().options].map((o) => o.textContent))
      .toEqual(["roth (192.168.1.40)", "roth (192.168.1.29)"]));
  });

  it("picks the newest one, which is the one the user just started", async () => {
    const onPair = vi.fn().mockResolvedValue(true);
    open({ loadRequests: async () => [LAPTOP, PHONE], onPair });

    await submit();

    await waitFor(() => expect(onPair).toHaveBeenCalledWith("bbbb", "1234", "Living Room TV"));
  });

  it("pairs the one the user chose instead", async () => {
    const onPair = vi.fn().mockResolvedValue(true);
    open({ loadRequests: async () => [LAPTOP, PHONE], onPair });
    await waitFor(() => expect(requestList().options).toHaveLength(2));

    fireEvent.change(requestList(), { target: { value: "aaaa" } });
    await submit();

    await waitFor(() => expect(onPair).toHaveBeenCalledWith("aaaa", "1234", "Living Room TV"));
  });

  it("keeps the user's choice when the list is read again", async () => {
    vi.useFakeTimers();
    const onPair = vi.fn().mockResolvedValue(true);
    open({ loadRequests: async () => [LAPTOP, PHONE], onPair });
    await act(() => vi.advanceTimersByTimeAsync(0));
    fireEvent.change(requestList(), { target: { value: "aaaa" } });

    await act(() => vi.advanceTimersByTimeAsync(2000));

    expect(requestList().value).toBe("aaaa");
  });

  it("falls back to the newest one when the chosen one is gone", async () => {
    vi.useFakeTimers();
    let requests = [LAPTOP, PHONE];
    open({ loadRequests: async () => requests });
    await act(() => vi.advanceTimersByTimeAsync(0));
    fireEvent.change(requestList(), { target: { value: "aaaa" } });

    requests = [PHONE];
    await act(() => vi.advanceTimersByTimeAsync(2000));

    expect(requestList().value).toBe("bbbb");
  });

  it("tells the user to start pairing on the client while there is none", async () => {
    open({ loadRequests: async () => [] });

    expect(await screen.findByText(/No pairing request yet/)).toBeTruthy();
    fill("1234");
    expect(pairButton().disabled).toBe(true);
    expect(screen.queryByRole("button", { name: "Delete request" })).toBeNull();
  });

  it("says so when Sunshine could not be asked, rather than that there is none", async () => {
    open({ loadRequests: async () => null });

    expect(await screen.findByText(/Could not read the pairing requests/)).toBeTruthy();
    expect(screen.queryByText(/No pairing request yet/)).toBeNull();
    fill("1234");
    expect(pairButton().disabled).toBe(true);
  });

  it("says neither before Sunshine has answered", () => {
    open({ loadRequests: () => new Promise(() => {}) });

    expect(screen.queryByText(/No pairing request yet/)).toBeNull();
    expect(screen.queryByText(/Could not read the pairing requests/)).toBeNull();
    fill("1234");
    expect(pairButton().disabled).toBe(true);
  });

  it("looks again every two seconds, so a request started later shows up", async () => {
    vi.useFakeTimers();
    const loadRequests = vi.fn().mockResolvedValue([]);
    open({ loadRequests });
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(loadRequests).toHaveBeenCalledTimes(1);

    await act(() => vi.advanceTimersByTimeAsync(1999));
    expect(loadRequests).toHaveBeenCalledTimes(1);
    loadRequests.mockResolvedValue([LAPTOP]);
    await act(() => vi.advanceTimersByTimeAsync(1));

    expect(loadRequests).toHaveBeenCalledTimes(2);
    expect(requestList().value).toBe("aaaa");
  });

  it("does not look while a pairing is in flight, and looks right after it", async () => {
    // Sunshine's web server takes no other connection while it holds the PIN
    // request open - every read in that time fails and would claim Sunshine
    // cannot be reached
    vi.useFakeTimers();
    let finish: (value: boolean) => void = () => {};
    const loadRequests = vi.fn().mockResolvedValue([LAPTOP]);
    open({ loadRequests, onPair: () => new Promise<boolean>((r) => { finish = r; }) });
    await act(() => vi.advanceTimersByTimeAsync(0));
    fill("1234");
    fireEvent.click(pairButton());
    const before = loadRequests.mock.calls.length;

    await act(() => vi.advanceTimersByTimeAsync(10000));
    expect(loadRequests).toHaveBeenCalledTimes(before);

    await act(async () => finish(false));
    expect(loadRequests).toHaveBeenCalledTimes(before + 1);
  });

  it("stops looking once it is closed", async () => {
    vi.useFakeTimers();
    const loadRequests = vi.fn().mockResolvedValue([]);
    const view = open({ loadRequests });
    await act(() => vi.advanceTimersByTimeAsync(0));

    view.unmount();
    await act(() => vi.advanceTimersByTimeAsync(10000));

    expect(loadRequests).toHaveBeenCalledTimes(1);
  });
});

describe("deleting a request", () => {
  it("deletes the chosen one and shows the list without it right away", async () => {
    // What frees a client that gave up: Sunshine refuses it a new request
    // while the old one is open
    let requests = [LAPTOP, PHONE];
    const onCancelRequest = vi.fn(async (id: string) => {
      requests = requests.filter((r) => r.id !== id);
      return true;
    });
    open({ loadRequests: async () => requests, onCancelRequest });
    await waitFor(() => expect(requestList().options).toHaveLength(2));
    fireEvent.change(requestList(), { target: { value: "aaaa" } });

    fireEvent.click(deleteButton());

    await waitFor(() => expect(onCancelRequest).toHaveBeenCalledWith("aaaa"));
    await waitFor(() => expect(requestList().options).toHaveLength(1));
  });

  it("is not offered while a pairing is in flight", async () => {
    open({ onPair: () => new Promise<boolean>(() => {}) });

    await submit();

    await waitFor(() => expect(deleteButton().disabled).toBe(true));
  });
});

describe("pairing", () => {
  it("gives the submit the click feedback the rest of the client gives", async () => {
    open();

    await submit();

    await waitFor(() => expect(played).toEqual(["https://steamloopback.host/sounds/deck_ui_side_menu_fly_in.wav"]));
  });

  it("sends the request, the PIN and the client name the user typed", async () => {
    const onPair = vi.fn().mockResolvedValue(true);
    open({ onPair });

    await submit();

    await waitFor(() => expect(onPair).toHaveBeenCalledWith("aaaa", "1234", "Living Room TV"));
  });

  it("can be closed without pairing anything", async () => {
    const closeModal = vi.fn();
    const onPair = vi.fn().mockResolvedValue(true);
    open({ closeModal, onPair });
    fill("1234");

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    expect(closeModal).toHaveBeenCalled();
    expect(onPair).not.toHaveBeenCalled();
  });

  it("closes itself once the client is paired", async () => {
    const closeModal = vi.fn();
    open({ closeModal });

    await submit();

    await waitFor(() => expect(closeModal).toHaveBeenCalled());
  });

  it("stays open and tells the user to start over when the pairing did not work", async () => {
    const closeModal = vi.fn();
    open({ closeModal, onPair: async () => false });

    await submit("9999");

    expect(await screen.findByText(
      "Pairing failed. Start pairing on the client again and enter its new PIN.")).toBeTruthy();
    expect(closeModal).not.toHaveBeenCalled();
  });

  it("reads the requests again after an attempt, which Sunshine has dropped", async () => {
    let requests = [LAPTOP];
    open({
      loadRequests: async () => requests,
      onPair: async () => { requests = []; return false; },
    });

    await submit();

    expect(await screen.findByText(/No pairing request yet/)).toBeTruthy();
  });

  it("shows that it is waiting while the backend is working", async () => {
    let release: (value: boolean) => void = () => {};
    open({ onPair: () => new Promise<boolean>((r) => { release = r; }) });

    await submit();

    expect(await screen.findByText("Waiting for response...")).toBeTruthy();
    release(false);
    await waitFor(() => expect(screen.queryByText("Waiting for response...")).toBeNull());
  });

  it("cannot be submitted twice while the first attempt is in flight", async () => {
    const onPair = vi.fn(() => new Promise<boolean>(() => {}));
    open({ onPair });

    await submit();
    await waitFor(() => expect(pairButton().disabled).toBe(true));

    fireEvent.click(pairButton());
    expect(onPair).toHaveBeenCalledTimes(1);
  });

  it("will not submit without a PIN of four digits", async () => {
    open();
    await waitFor(() => expect(requestList().value).toBe("aaaa"));

    fill("123");

    expect(pairButton().disabled).toBe(true);
  });

  it("will not submit without a client name", async () => {
    open();
    await waitFor(() => expect(requestList().value).toBe("aaaa"));

    fill("1234", "");

    expect(pairButton().disabled).toBe(true);
  });

  it("accepts a client name of one character", async () => {
    open();

    fill("1234", "x");

    await waitFor(() => expect(pairButton().disabled).toBe(false));
  });

  it("refuses a fifth digit rather than sending a truncated PIN", () => {
    open();
    fill("1234");

    fireEvent.change(field("PIN"), { target: { value: "12345" } });

    expect((field("PIN") as HTMLInputElement).value).toBe("1234");
  });

  it("refuses anything that is not a digit", () => {
    open();

    fireEvent.change(field("PIN"), { target: { value: "12a4" } });

    expect((field("PIN") as HTMLInputElement).value).toBe("");
  });

  it("lets the user correct the PIN by deleting it", async () => {
    open();
    fill("1234");

    fireEvent.change(field("PIN"), { target: { value: "" } });

    expect((field("PIN") as HTMLInputElement).value).toBe("");
    await waitFor(() => expect(requestList().value).toBe("aaaa"));
    expect(pairButton().disabled).toBe(true);
  });

  it("offers to clear a field only once it holds something", () => {
    open();

    expect(textFieldProps.every((p) => p.bShowClearAction === false)).toBe(true);

    fill("1234");

    const filled = ["Living Room TV", "1234"].map((value) =>
      [...textFieldProps].reverse().find((p) => p.value === value)!);
    expect(filled.every((p) => p.bShowClearAction === true)).toBe(true);
  });

  it("keeps the PIN field numeric for the on-screen keyboard", () => {
    open();

    const pin = textFieldProps.find((p) => String(p.description).startsWith("The PIN"));
    expect(pin!.mustBeNumeric).toBe(true);
    expect(textFieldProps.filter((p) => p.mustBeNumeric === true)).toHaveLength(1);
  });

  it("tells the user how many digits the PIN has", () => {
    // The only place that says it - the field itself accepts any length
    open();

    expect(textFieldProps.map((p) => p.description)).toContain(
      "The PIN as shown on the client / device you want to pair (4 digits)");
  });

  it("clears the failure message when the PIN is retyped", async () => {
    open({ onPair: async () => false });
    await submit("9999");
    await screen.findByText(/Pairing failed/);

    fireEvent.change(field("PIN"), { target: { value: "1111" } });

    expect(screen.queryByText(/Pairing failed/)).toBeNull();
  });
});
