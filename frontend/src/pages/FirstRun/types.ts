import type { InstallType } from '@/generated/constants';

export interface EmulatorStatus {
  required: boolean;
  available: boolean;
}

// Hand written, the route has no response model.
export type FirstRunStatus =
  | { first_run_complete: true }
  | { first_run_complete: false; owner_exists: boolean; emulators: EmulatorStatus[] };

export interface OwnerStatus {
  owner_broken: boolean;
}

export interface EmulatorStatusData {
  slug: string;
  install_type: InstallType;
  binary_detected: boolean;
  binary_path: string | null;
  installer_present: boolean;
  status: 'idle' | 'complete' | 'error' | 'installer_launched' | 'cloning' | 'downloading';
  error: string | null;
  install_path: string | null;
}
