import { forwardToGateway } from '../../../../../lib/gateway-proxy';

export const runtime = 'edge';
export const dynamic = 'force-dynamic';

export async function GET(req: Request): Promise<Response> {
  return forwardToGateway(req, '/stream/map', new URL(req.url).search);
}
