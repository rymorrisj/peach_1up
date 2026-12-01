import { Button, FormField, Input, Modal, Textarea } from '@/ui';
import LaunchCommandList from '@/components/LaunchCommandList';
import { useAppContext } from '@/context/useAppContext';
import { DGVOODOO2_SUPPORTED_PLATFORMS } from '@/generated/constants';
import type { EmulatorCatalogSlug } from '@/generated/constants';
import type {
  EmulatorEntry,
  ProfileForm as ProfileFormData,
  ProfileModalState,
} from '@/types/profiles';

const SELECT_CLASS =
  'w-full rounded-md border border-neutral-300 bg-surface-2 px-3 py-2 text-sm text-neutral-900 focus:border-accent focus:outline-none dark:border-neutral-700 dark:text-neutral-100';

interface ProfileFormProps {
  modal: ProfileModalState;
  form: ProfileFormData;
  formErrors: Partial<Record<keyof ProfileFormData, string>>;
  submitError: string | null;
  submitting: boolean;
  emulators: EmulatorEntry[];
  platformOptions: Array<{ value: string; label: string }>;
  emulatorOptions: Array<{ value: string; label: string }>;
  setField: <K extends keyof ProfileFormData>(key: K, value: ProfileFormData[K]) => void;
  onSubmit: () => void;
  onClose: () => void;
}

export function ProfileForm({
  modal,
  form,
  formErrors,
  submitError,
  submitting,
  emulators,
  platformOptions,
  emulatorOptions,
  setField,
  onSubmit,
  onClose,
}: ProfileFormProps) {
  const { activeUser } = useAppContext().state;
  const isAdmin = activeUser?.is_admin || activeUser?.is_owner;
  const modalTitle = modal?.mode === 'create' ? 'Add Launch Profile' : 'Edit Launch Profile';

  return (
    <Modal
      open={modal !== null}
      title={modalTitle}
      onClose={onClose}
      busy={submitting}
      footer={
        <>
          <Button variant="ghost" onClick={onClose} disabled={submitting}>
            Cancel
          </Button>
          <Button onClick={onSubmit} loading={submitting}>
            {modal?.mode === 'create' ? 'Add Profile' : 'Save Changes'}
          </Button>
        </>
      }
    >
      <FormField label="Name" htmlFor="lp-name" required error={formErrors.name}>
        <Input
          id="lp-name"
          value={form.name}
          onChange={(e) => setField('name', e.target.value)}
          placeholder="DOS 486DX2 / SoundBlaster 16"
          hasError={!!formErrors.name}
        />
      </FormField>

      <FormField
        label="Slug"
        htmlFor="lp-slug"
        required
        hint="Unique identifier, auto-filled from name"
        error={formErrors.slug}
      >
        <Input
          id="lp-slug"
          value={form.slug}
          onChange={(e) => setField('slug', e.target.value)}
          placeholder="dos-486dx2-sb16"
          hasError={!!formErrors.slug}
        />
      </FormField>

      <FormField
        label="Emulator Slug"
        htmlFor="lp-emulator"
        required
        error={formErrors.emulator_slug}
      >
        <select
          id="lp-emulator"
          value={form.emulator_slug}
          onChange={(e) => setField('emulator_slug', e.target.value as EmulatorCatalogSlug | '')}
          className={SELECT_CLASS}
        >
          <option value="">— Select emulator —</option>
          {emulatorOptions.map((e) => (
            <option key={e.value} value={e.value}>
              {e.label}
            </option>
          ))}
        </select>
      </FormField>

      <FormField label="Platform" htmlFor="lp-platform" required error={formErrors.platform}>
        <select
          id="lp-platform"
          value={form.platform}
          onChange={(e) => setField('platform', e.target.value)}
          className={SELECT_CLASS}
        >
          <option value="">Select platform</option>
          {platformOptions.map((e) => (
            <option key={e.value} value={e.value}>
              {e.label}
            </option>
          ))}
        </select>
      </FormField>

      <FormField
        label="Extra Arguments"
        htmlFor="lp-args"
        hint="Additional command-line flags passed to the emulator"
      >
        <Input
          id="lp-args"
          value={form.extra_args}
          onChange={(e) => setField('extra_args', e.target.value)}
          placeholder="-fullscreen"
        />
      </FormField>

      <FormField
        label="Enable networking"
        htmlFor="lp-networking"
        hint="When off, the emulator's network adapter is disabled. Enable only if this software requires a network connection."
      >
        <div className="mt-1 flex items-center gap-3">
          <button
            id="lp-networking"
            type="button"
            role="switch"
            aria-checked={form.enable_networking}
            onClick={() => setField('enable_networking', !form.enable_networking)}
            className={`relative inline-flex h-6 w-11 items-center rounded-full transition-colors focus:outline-none focus:ring-2 focus:ring-accent focus:ring-offset-2 ${
              form.enable_networking ? 'bg-accent' : 'bg-neutral-300 dark:bg-neutral-600'
            }`}
          >
            <span
              className={`inline-block h-4 w-4 transform rounded-full bg-white shadow transition-transform ${
                form.enable_networking ? 'translate-x-6' : 'translate-x-1'
              }`}
            />
          </button>
          <span className="text-sm text-neutral-600 dark:text-neutral-300">
            {form.enable_networking ? 'On' : 'Off (default)'}
          </span>
        </div>
      </FormField>

      {DGVOODOO2_SUPPORTED_PLATFORMS.includes(form.platform) && (
        <FormField
          label="dgVoodoo2 (3D compatibility)"
          htmlFor="lp-dgvoodoo2"
          hint="Injects dgVoodoo2 shims for games requiring legacy Direct3D support. Place DLLs in library/system/tools/dgvoodoo2/."
        >
          <div className="mt-1 flex items-center gap-3">
            <button
              id="lp-dgvoodoo2"
              type="button"
              role="switch"
              aria-checked={form.enable_dgvoodoo2}
              onClick={() => setField('enable_dgvoodoo2', !form.enable_dgvoodoo2)}
              className={`relative inline-flex h-6 w-11 items-center rounded-full transition-colors focus:outline-none focus:ring-2 focus:ring-accent focus:ring-offset-2 ${
                form.enable_dgvoodoo2 ? 'bg-accent' : 'bg-neutral-300 dark:bg-neutral-600'
              }`}
            >
              <span
                className={`inline-block h-4 w-4 transform rounded-full bg-white shadow transition-transform ${
                  form.enable_dgvoodoo2 ? 'translate-x-6' : 'translate-x-1'
                }`}
              />
            </button>
            <span className="text-sm text-neutral-600 dark:text-neutral-300">
              {form.enable_dgvoodoo2 ? 'On' : 'Off (default)'}
            </span>
          </div>
        </FormField>
      )}

      <FormField label="Notes" htmlFor="lp-notes">
        <Textarea
          id="lp-notes"
          value={form.notes}
          onChange={(e) => setField('notes', e.target.value)}
          placeholder="Any notes about this launch profile…"
          rows={2}
        />
      </FormField>

      <FormField
        label="Launch commands"
        hint="Default commands run when launching software with this profile"
      >
        <LaunchCommandList
          value={form.launch_commands}
          onChange={(v) => setField('launch_commands', v)}
          disabled={submitting}
        />
      </FormField>

      {isAdmin && emulators.find((e) => e.slug === form.emulator_slug)?.container_enabled && (
        <FormField
          label="AppContainer"
          htmlFor="lp-container"
          hint="Override the emulator's default AppContainer setting for this profile"
        >
          <select
            id="lp-container"
            value={form.container_enabled === null ? '' : form.container_enabled ? 'true' : 'false'}
            onChange={(e) => {
              const v = e.target.value;
              setField('container_enabled', v === '' ? null : v === 'true');
            }}
            className={SELECT_CLASS}
          >
            <option value="">Default (use emulator setting)</option>
            <option value="true">Enabled</option>
            <option value="false">Disabled</option>
          </select>
        </FormField>
      )}

      {submitError && (
        <p role="alert" className="text-sm text-error">
          ❌ {submitError}
        </p>
      )}
    </Modal>
  );
}
