import { BootLoader } from '../components/ux/boot-loader';

/**
 * Global route fallback. Next swaps it out the moment the destination segment
 * is ready, so the boot state is never kept on screen as an artificial delay.
 */
export default function Loading() {
  return <BootLoader />;
}
