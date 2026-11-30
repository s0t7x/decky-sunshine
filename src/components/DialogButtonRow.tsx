import { FC, ReactNode } from "react";
import { Field } from "@decky/ui";

// Buttons in a dialog: side by side in a row of their own, the way Steam's
// settings show them. Directly in the dialog a disabled button takes on the
// background colour and cannot be told from it.
export const DialogButtonRow: FC<{ children?: ReactNode }> = ({ children }) => (
  <Field focusable={false} bottomSeparator="none">
    <div style={{ display: 'flex', gap: '0.5em' }}>{children}</div>
  </Field>
);
