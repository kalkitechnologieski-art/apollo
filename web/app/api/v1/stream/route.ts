import { forwardToGateway } from '../../../../lib/gateway-proxy';

/**
 * Edge runtime on purpose: it has no function wall-clock ceiling, and this route is a
 * long-lived text/event-stream. A Node function would be killed mid-stream and the console
 * would reconnect in a loop.
 */
export const runtime = 'edge';
export const dynamic = 'force-dynamic';

export async function GET(req: Request): Promise<Response> {
  return forwardToGateway(req, '/stream', new URL(req.url).search);
}
