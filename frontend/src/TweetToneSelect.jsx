import React from 'react';

const tones = {
  witty: 'Witty',
  dry: 'Dry/Sarcastic',
  hype: 'Hype',
  jealous: 'Playfully Jealous',
  straightforward: 'Straightforward',
};

export default function TweetToneSelect({value, onChange, disabled}) {
  return <label>Tweet tone
    <select value={value} onChange={event => onChange(event.target.value)} disabled={disabled}>
      {Object.entries(tones).map(([tone, label]) => <option key={tone} value={tone}>{label}</option>)}
    </select>
  </label>;
}
