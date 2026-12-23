import { forwardToGateway } from '../../../../../lib/gateway-proxy';

/**
 * Edge runtime for the same reason as the SSE routes: the export is a streamed CSV that can run
 * for minutes, and a Node function would be cut off mid-body — leaving the operator working from
 * half a lead list with nothing to tell them which half.
 */
export const runtime = 'edge';
export const dynamic = 'force-dynamic';

export async function GET(req: Request): Promise<Response> {
  return forwardToGateway(req, '/leads/export', new URL(req.url).search);
}
