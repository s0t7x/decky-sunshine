import { FC, ReactNode } from "react";

// The buttons at the bottom of a dialog: side by side, and set off from the
// fields above so they read as buttons
export const DialogButtonRow: FC<{ children?: ReactNode }> = ({ children }) => (
  <div style={{ display: 'flex', gap: '0.5em', marginTop: '1em' }}>{children}</div>
);
