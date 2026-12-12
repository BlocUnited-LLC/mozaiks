import { useRef, useState } from 'react';
import { Button } from '../primitives/Button.jsx';

const helpfulnessChoices = [
  { label: 'Helpful', value: true },
  { label: 'Not helpful', value: false },
];

/** A short, contextual question. The app supplies its own authenticated save action. */
export function InAppFeedback({
  question = 'Was this helpful?',
  choices = helpfulnessChoices,
  onSubmit,
}) {
  const sending = useRef(false);
  const [status, setStatus] = useState('idle');

  async function submit(value) {
    if (sending.current || status === 'saved') return;
    sending.current = true;
    setStatus('sending');
    try {
      await onSubmit(value);
      setStatus('saved');
    } catch {
      setStatus('error');
    } finally {
      sending.current = false;
    }
  }

  if (status === 'saved') return <p role="status">Thanks for your feedback.</p>;
  return (
    <fieldset disabled={status === 'sending'}>
      <legend>{question}</legend>
      <div className="mt-2 flex flex-wrap gap-2">
        {choices.map(choice => (
          <Button key={String(choice.value)} type="button" variant="outline" size="sm" onClick={() => submit(choice.value)}>
            {choice.label}
          </Button>
        ))}
      </div>
      {status === 'sending' && <p role="status">Sending feedback…</p>}
      {status === 'error' && <p role="alert">Feedback could not be saved. Try again.</p>}
    </fieldset>
  );
}
