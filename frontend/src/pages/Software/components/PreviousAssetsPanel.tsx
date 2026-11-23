import { Radio, RadioGroup } from '@/ui';

export type PreviousAssetsChoice = 'replace' | 'keep';

interface PreviousAssetsPanelProps {
  /** Fetched images already saved, when the server reported it. */
  count: number | null | undefined;
  value: PreviousAssetsChoice | undefined;
  onChange: (choice: PreviousAssetsChoice) => void;
  /** True when a cover image is picked, so both choices end by setting it. */
  coverChosen: boolean;
  disabled: boolean;
}

export function PreviousAssetsPanel({
  count,
  value,
  onChange,
  coverChosen,
  disabled,
}: PreviousAssetsPanelProps) {
  return (
    <section
      aria-label="Previously fetched images"
      className="space-y-2 rounded-md border border-amber-600/50 bg-amber-950/30 p-3"
    >
      <p className="text-sm text-amber-300">
        {count
          ? `This game's linked media already has ${count} fetched image${count === 1 ? '' : 's'}.`
          : "This game's linked media may already have fetched images."}{' '}
        What should happen to them?
      </p>
      <RadioGroup
        value={value ?? ''}
        onValueChange={(v) => onChange(v as PreviousAssetsChoice)}
        disabled={disabled}
      >
        <Radio value="keep" label="Keep them and add only selected images not already saved" />
        <Radio
          value="replace"
          label="Replace them, deleting their files when nothing else uses them"
        />
      </RadioGroup>
      <ul className="list-disc space-y-1 pl-5 text-xs text-amber-200">
        <li>Replace also clears covers that point at the removed images.</li>
        <li>
          {coverChosen
            ? 'Either way, the game cover is then set to the image you chose.'
            : 'Either way, no new game cover is set.'}
        </li>
        <li>Media you added yourself is never touched.</li>
      </ul>
    </section>
  );
}
