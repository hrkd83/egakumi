import { tryJsonRequest, tryRequestHeaders, type TryCredential } from "./api-auth/try-credential.ts";
import type { SpeechModel } from "./model-types.ts";
import type { SpeechInput } from "./speech-request.ts";

/** TTSはJSON、STTは選択ファイルのmultipartとして送り、形式に合わないContent-Typeを付けません。 */
export function buildSpeechExecutionRequest(model: SpeechModel, input: SpeechInput, credential: TryCredential, file: File | null): RequestInit {
  if (model.kind === "tts") return tryJsonRequest(credential, input);
  const value = { ...input, authentication: credential.authentication };
  if (!file) throw new Error("Audio file is required");
  const body = new FormData(); body.append("input", JSON.stringify(value)); body.append("file", file);
  return { method: "POST", credentials: "same-origin", cache: "no-store", redirect: "error", headers: tryRequestHeaders(credential), body };
}
