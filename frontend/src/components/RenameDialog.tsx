import {t} from '../i18n';
import {useEffect, useId, useRef, useState, type FormEvent} from 'react';

export function RenameDialog({label, initial, close, save}: {
  label: string; initial: string; close: () => void; save: (value: string) => Promise<void>;
}) {
  const titleId = useId();
  const dialog = useRef<HTMLDialogElement>(null);
  const field = useRef<HTMLInputElement>(null);
  const [value, setValue] = useState(initial);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    const element = dialog.current;
    const opener = document.activeElement;
    element?.showModal();
    field.current?.select();
    return () => {
      element?.close();
      if (opener instanceof HTMLElement) opener.focus();
    };
  }, []);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || !value.trim()) return;
    setBusy(true);
    setError('');
    try {
      await save(value.trim());
      close();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
      setBusy(false);
    }
  }

  return <dialog ref={dialog} className="rename-dialog" aria-labelledby={titleId} onCancel={event => {
    event.preventDefault();
    if (!busy) close();
  }}>
    <form onSubmit={event => void submit(event)}>
      <h2 id={titleId}>{t("重命名", "Rename")}</h2>
      <label>{label}<input ref={field} required maxLength={200} value={value} readOnly={busy}
        onChange={event => setValue(event.target.value)}/></label>
      {error && <p role="alert" className="danger">{error}</p>}
      <div className="form-actions">
        <button type="button" className="button" disabled={busy} onClick={close}>{t("取消", "Cancel")}</button>
        <button type="submit" className="button primary" disabled={busy || !value.trim()}>{t("保存", "Save")}</button>
      </div>
    </form>
  </dialog>;
}
