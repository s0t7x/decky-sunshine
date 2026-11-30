import { FC, ReactNode } from "react";
import { Field } from "@decky/ui";

// The buttons at the bottom of a dialog, in a row of their own the way Steam's
// settings show buttons: directly in the dialog a disabled button takes on the
// background colour and cannot be told from it. Laid out below rather than
// inline, because the inline column is narrower than two buttons at Steam's
// minimum width; right-aligned, so they end where the fields above end.
export const DialogButtonRow: FC<{ children?: ReactNode }> = ({ children }) => (
  <Field focusable={false} bottomSeparator="none" childrenLayout="below">
    <div style={{ display: 'flex', gap: '0.5em', justifyContent: 'flex-end' }}>{children}</div>
  </Field>
);
