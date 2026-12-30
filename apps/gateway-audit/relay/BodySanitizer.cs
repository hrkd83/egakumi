using System.Globalization;
using System.Text;
using System.Text.RegularExpressions;

internal delegate void WriteAuditText(ReadOnlySpan<char> value);

internal sealed class BodySanitizer(string format, WriteAuditText write, bool observeEvents = false)
{
    private static readonly Regex Jwt = new(
        @"\AeyJ[A-Za-z0-9_-]+\.(?:[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+|[A-Za-z0-9_-]*\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)\z",
        RegexOptions.NonBacktracking);
    private static readonly Regex ConnectionSession = new(
        @"\Acs2\.[a-f0-9]{64}\.[a-f0-9]{64}\z", RegexOptions.NonBacktracking);

    private readonly Decoder decoder = new UTF8Encoding(false, true).GetDecoder();
    private readonly ITextFilter filter = format switch
    {
        "json" => new JsonFilter(write, observeEvents),
        "sse" => new SseFilter(write),
        _ => new LiteralFilter(write),
    };

    public void Accept(ReadOnlySpan<byte> value) => Decode(value, false);

    public string? TakeEventType() => (filter as JsonFilter)?.TakeEventType();

    public void Complete(bool complete)
    {
        if (complete)
            Decode(ReadOnlySpan<byte>.Empty, true);
        filter.Complete(complete);
    }

    private void Decode(ReadOnlySpan<byte> value, bool finish)
    {
        Span<char> characters = stackalloc char[512];
        do
        {
            decoder.Convert(value, characters, finish, out var used, out var written, out _);
            foreach (var character in characters[..written])
                filter.Accept(character);
            value = value[used..];
        } while (!value.IsEmpty);
    }

    private interface ITextFilter
    {
        void Accept(char value);
        void Complete(bool complete);
    }

    private static bool IsCredentialName(ReadOnlySpan<char> name, bool includeBinaryFields = false)
    {
        if (name.Length is 0 or > 80)
            return false;
        Span<char> normalized = stackalloc char[name.Length];
        var count = 0;
        foreach (var character in name)
        {
            if (character is not ('_' or '-' or '.'))
                normalized[count++] = char.ToLowerInvariant(character);
        }
        return normalized[..count] is "authorization" or "proxyauthorization" or "xcorel7ingress" or
            "password" or "passwd" or "clientsecret" or "accesstoken" or "refreshtoken" or
            "sessiontoken" or "idtoken" or "authorizationcode" or "codeverifier" or "clientassertion" or
            "apikey" or "ocpapimsubscriptionkey" or "subscriptionkey" or "xapikey" or "cookie" or "setcookie" or
            "xsas" or "sastoken" or "sharedaccesssignature" or "signedurl" or "privatekey" or "connectionstring" or
            "provisionalconnectionsession" or "candidatesession" or "connectionsession" or "xcoreconnectionsession" or
            "pollsecret" or "loginurl" or "callbackticket" or "launchsecret" or "xcorecallticket" or
            "accountkey" or "xamzsignature" or "xamzcredential" or "xgoogsignature" or "xgoogcredential" ||
            (includeBinaryFields && normalized[..count] is ("b64json" or "audiobase64" or "imagebase64" or "attachmentbase64"));
    }

    private static void WriteChar(WriteAuditText output, char value)
    {
        Span<char> single = stackalloc char[1];
        single[0] = value;
        output(single);
    }

    // Bounded lookahead keeps a split credential or signed URL out of the queue until classified.
    private sealed class LiteralFilter(WriteAuditText output) : ITextFilter
    {
        private readonly char[] token = new char[2048];
        private int length;
        private bool redactNext;
        private bool omitRemainder;
        private bool streamRemainder;
        private bool pem;
        private bool pemHeader;
        private bool pemEnding;
        private char secretQuote;
        private bool escapingQuote;

        public void Accept(char value)
        {
            if (secretQuote != '\0')
            {
                if (!escapingQuote && value == secretQuote)
                {
                    secretQuote = '\0';
                    WriteChar(output, value);
                }
                escapingQuote = !escapingQuote && value == '\\';
                return;
            }
            // PEM labels can contain spaces. Inspect the bounded header as a whole.
            if (value == ' ' && !pem && !omitRemainder && !streamRemainder &&
                token.AsSpan(0, length).Equals("-----BEGIN", StringComparison.Ordinal))
                pemHeader = true;
            if ((pemHeader && value == ' ') ||
                !(char.IsWhiteSpace(value) || value is '"' or '\'' or '<' or '>' or '(' or ')' or '{' or '}' or '[' or ']'))
            {
                if (omitRemainder)
                    return;
                if (streamRemainder)
                {
                    WriteChar(output, value);
                    return;
                }
                token[length++] = value;
                if (length == token.Length || (pemHeader && length > 16 && value == '-' &&
                    token.AsSpan(0, length).EndsWith("-----", StringComparison.Ordinal)))
                    Flush(length == token.Length);
                return;
            }
            Flush(false);
            omitRemainder = streamRemainder = false;
            WriteChar(output, value);
            if (redactNext && value is ('"' or '\''))
            {
                secretQuote = value;
                redactNext = false;
                output("[REDACTED]");
            }
        }

        public void Complete(bool complete)
        {
            if (complete)
                Flush(false);
            length = 0;
            redactNext = omitRemainder = streamRemainder = pem = pemHeader = pemEnding = false;
            secretQuote = '\0';
            escapingQuote = false;
        }

        private void Flush(bool atLimit)
        {
            if (length == 0)
                return;
            ReadOnlySpan<char> value = token.AsSpan(0, length);
            length = 0;
            if (pem)
            {
                pemEnding |= value.StartsWith("-----END", StringComparison.OrdinalIgnoreCase);
                if (pemEnding && value.Length > 5 && value.EndsWith("-----", StringComparison.Ordinal))
                    pem = pemEnding = false;
                omitRemainder = atLimit;
                return;
            }
            if (pemHeader)
            {
                pemHeader = false;
                if (value.StartsWith("-----BEGIN ", StringComparison.Ordinal) &&
                    value.EndsWith("PRIVATE KEY-----", StringComparison.Ordinal))
                {
                    output("[REDACTED]");
                    pem = true;
                    redactNext = false;
                    return;
                }
            }
            var isAuthScheme = IsAuthScheme(value);
            const string icePasswordPrefix = "a=ice-pwd:";
            var icePassword = value.StartsWith(icePasswordPrefix, StringComparison.OrdinalIgnoreCase);
            var assignmentIndex = value.IndexOfAny(':', '=');
            var assignment = assignmentIndex > 0 && IsCredentialName(value[..assignmentIndex], includeBinaryFields: true);
            if (isAuthScheme || (assignment && assignmentIndex == value.Length - 1))
            {
                output(value);
                redactNext = true;
            }
            else if (redactNext || assignment || IsCredentialValue(value, atLimit))
            {
                output("[REDACTED]");
                redactNext = assignment && IsAuthScheme(value[(assignmentIndex + 1)..]);
                omitRemainder = atLimit;
            }
            else if (icePassword ||
                (assignmentIndex > 0 && IsAssignmentName(value[..assignmentIndex]) &&
                    IsCredentialValue(value[(assignmentIndex + 1)..], atLimit)))
            {
                var separator = icePassword ? icePasswordPrefix.Length : assignmentIndex + 1;
                output(value[..separator]);
                output("[REDACTED]");
                omitRemainder = atLimit;
            }
            else
            {
                output(value);
                streamRemainder = atLimit;
            }
        }

        private static bool IsAuthScheme(ReadOnlySpan<char> value) =>
            value.Equals("Bearer", StringComparison.OrdinalIgnoreCase) ||
            value.Equals("Basic", StringComparison.OrdinalIgnoreCase);

        private static bool IsAssignmentName(ReadOnlySpan<char> value)
        {
            if (!char.IsAsciiLetter(value[0]))
                return false;
            foreach (var character in value)
            {
                if (!char.IsAsciiLetterOrDigit(character) && character is not ('_' or '-' or '.'))
                    return false;
            }
            return true;
        }

        private static bool IsCredentialValue(ReadOnlySpan<char> value, bool atLimit)
        {
            if (IsCredentialValueToken(value, atLimit))
                return true;
            if (value.StartsWith("http://", StringComparison.OrdinalIgnoreCase) ||
                value.StartsWith("https://", StringComparison.OrdinalIgnoreCase))
                // The rest of an oversized URL may contain a signature beyond lookahead.
                return atLimit || IsSignedUrl(value);
            return (value.IndexOfAny('?', '#', '&') >= 0 || value.Contains("%3f", StringComparison.OrdinalIgnoreCase) ||
                    value.Contains("%23", StringComparison.OrdinalIgnoreCase)) && IsSignedUrl(value);
        }

        private static bool IsCredentialValueToken(ReadOnlySpan<char> value, bool atLimit = false)
        {
            // Credentials may be quoted or followed by sentence punctuation in a prompt.
            var tokenValue = value.TrimEnd(".,;".AsSpan());
            if (tokenValue.StartsWith("eyJ", StringComparison.Ordinal) &&
                (Jwt.IsMatch(tokenValue) || (atLimit && tokenValue.Contains('.'))))
                return true;
            if (tokenValue.StartsWith("cs2.", StringComparison.Ordinal) && ConnectionSession.IsMatch(tokenValue))
                return true;
            if ((tokenValue.Length == 20 && tokenValue.StartsWith("AKIA", StringComparison.Ordinal)) ||
                (tokenValue.Length >= 24 && (tokenValue.StartsWith("sk-", StringComparison.OrdinalIgnoreCase) ||
                    tokenValue.StartsWith("ghp_", StringComparison.OrdinalIgnoreCase) ||
                    tokenValue.StartsWith("github_pat_", StringComparison.OrdinalIgnoreCase) ||
                    tokenValue.StartsWith("xoxb-", StringComparison.OrdinalIgnoreCase) ||
                    tokenValue.StartsWith("xoxp-", StringComparison.OrdinalIgnoreCase) ||
                    tokenValue.StartsWith("AIza", StringComparison.Ordinal))) ||
                (value.StartsWith("data:", StringComparison.OrdinalIgnoreCase) &&
                    value.Contains(";base64,", StringComparison.OrdinalIgnoreCase)))
                return true;
            return false;
        }

        private static bool IsSignedUrl(ReadOnlySpan<char> candidate)
        {
            var text = candidate.ToString();
            var absolute = Uri.TryCreate(text, UriKind.Absolute, out var uri) && uri.Scheme is "http" or "https";
            if (absolute && uri!.UserInfo.Length > 0)
                return true;
            var parameterStart = text.AsSpan().IndexOfAny('?', '#');
            if (parameterStart < 0 && !absolute && (text.Contains("%3f", StringComparison.OrdinalIgnoreCase) ||
                text.Contains("%23", StringComparison.OrdinalIgnoreCase)))
            {
                text = Uri.UnescapeDataString(text);
                parameterStart = text.AsSpan().IndexOfAny('?', '#');
            }
            if (parameterStart < 0 && (absolute || !text.Contains('&')))
                return false;
            var names = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            foreach (var parameter in text[(parameterStart + 1)..].Split('&', ';', '#'))
            {
                var equals = parameter.IndexOf('=');
                if (equals <= 0 || equals == parameter.Length - 1)
                    continue;
                var name = Uri.UnescapeDataString(parameter[..equals]);
                if (IsCredentialName(name) || IsCredentialValueToken(Uri.UnescapeDataString(parameter[(equals + 1)..])))
                    return true;
                names.Add(name);
            }
            var path = absolute ? uri!.AbsolutePath : parameterStart < 0 ? "" : text[..parameterStart];
            return (names.Contains("sig") && names.Contains("sv")) ||
                (names.Contains("Signature") && names.Contains("Key-Pair-Id") &&
                    (names.Contains("Expires") || names.Contains("Policy"))) ||
                (names.Contains("code") && names.Contains("state")) ||
                (names.Contains("launch") && path.Equals("/auth/connections/browser/launch", StringComparison.OrdinalIgnoreCase));
        }
    }

    private sealed class JsonFilter(WriteAuditText output, bool observeEvents = false) : ITextFilter
    {
        private enum State { Value, Done, KeyOrEnd, Key, Colon, FieldValue, FieldEnd, ElementOrEnd, Element, ElementEnd }
        private enum Number { Start, Sign, Zero, Integer, Dot, Fraction, ExponentStart, ExponentSign, Exponent }

        private readonly List<State> states = [State.Value];
        private readonly char[] fieldName = new char[81];
        private LiteralFilter? literal;
        private long fieldLength;
        private bool sensitiveField;
        private bool field;
        private bool readingEventType;
        private string? eventType;
        private bool quoted;
        private bool escaping;
        private int unicodeDigits;
        private int codePoint;
        private int maskedValueDepth = -1;
        private char scalar;
        private int scalarLength;
        private Number number;
        private bool Hidden => maskedValueDepth >= 0;
        private State Current { get => states[^1]; set => states[^1] = value; }

        // WebSocket audit bodies are arrays of event objects. Inspect only the event's
        // own type, never an input item's type or a nested tool result. No DOM buffering.
        public string? TakeEventType()
        {
            if (states.Count != 2 || Current != State.ElementEnd || quoted)
                return null;
            var result = eventType;
            eventType = null;
            return result;
        }

        public void Accept(char value)
        {
            if (quoted)
            {
                ReadString(value);
                return;
            }
            if (scalar != '\0')
            {
                if (value is ' ' or '\t' or '\r' or '\n' or ']' or '}' or ',')
                {
                    FinishScalar();
                }
                else
                {
                    ReadScalar(value);
                    return;
                }
            }
            if (value is ' ' or '\t' or '\r' or '\n')
            {
                Emit(value);
                return;
            }

            switch (Current)
            {
                case State.Value:
                case State.FieldValue:
                case State.Element:
                    StartValue(value);
                    break;
                case State.ElementOrEnd:
                    if (value == ']') Close(value);
                    else StartValue(value);
                    break;
                case State.KeyOrEnd:
                    if (value == '}') Close(value);
                    else if (value == '"') StartString(true);
                    else throw InvalidJson();
                    break;
                case State.Key:
                    if (value != '"') throw InvalidJson();
                    StartString(true);
                    break;
                case State.Colon:
                    if (value != ':') throw InvalidJson();
                    Emit(value);
                    Current = State.FieldValue;
                    break;
                case State.FieldEnd:
                case State.ElementEnd:
                    if (value == (Current == State.FieldEnd ? '}' : ']')) Close(value);
                    else if (value == ',')
                    {
                        Emit(value);
                        Current = Current == State.FieldEnd ? State.Key : State.Element;
                    }
                    else throw InvalidJson();
                    break;
                default:
                    throw InvalidJson();
            }
        }

        public void Complete(bool complete)
        {
            if (!complete)
                return;
            if (scalar != '\0')
                FinishScalar();
            if (quoted || states.Count != 1 || Current != State.Done)
                throw InvalidJson();
        }

        private void Emit(char value)
        {
            if (!Hidden)
                WriteChar(output, value);
        }

        private void StartValue(char value)
        {
            if (!Hidden && Current == State.FieldValue && sensitiveField)
            {
                output("\"[REDACTED]\"");
                maskedValueDepth = states.Count;
            }
            sensitiveField = false;
            switch (value)
            {
                case '{':
                case '[':
                    if (states.Count >= 129) throw InvalidJson();
                    Emit(value);
                    states.Add(value == '{' ? State.KeyOrEnd : State.ElementOrEnd);
                    break;
                case '"':
                    StartString(false);
                    break;
                case '-' or >= '0' and <= '9' or 't' or 'f' or 'n':
                    scalar = value;
                    scalarLength = 0;
                    number = Number.Start;
                    ReadScalar(value);
                    break;
                default:
                    throw InvalidJson();
            }
        }

        private static ReadOnlySpan<char> Keyword(char value) => value switch
        {
            't' => "true",
            'f' => "false",
            'n' => "null",
            _ => ReadOnlySpan<char>.Empty,
        };

        private void ReadScalar(char value)
        {
            var keyword = Keyword(scalar);
            if (keyword.IsEmpty)
            {
                number = (number, value) switch
                {
                    (Number.Start, '-') => Number.Sign,
                    (Number.Start or Number.Sign, '0') => Number.Zero,
                    (Number.Start or Number.Sign, >= '1' and <= '9') => Number.Integer,
                    (Number.Integer, >= '0' and <= '9') => Number.Integer,
                    (Number.Zero or Number.Integer, '.') => Number.Dot,
                    (Number.Dot or Number.Fraction, >= '0' and <= '9') => Number.Fraction,
                    (Number.Zero or Number.Integer or Number.Fraction, 'e' or 'E') => Number.ExponentStart,
                    (Number.ExponentStart, '-' or '+') => Number.ExponentSign,
                    (Number.ExponentStart or Number.ExponentSign or Number.Exponent, >= '0' and <= '9') => Number.Exponent,
                    _ => throw InvalidJson(),
                };
            }
            else if (scalarLength >= keyword.Length || value != keyword[scalarLength])
            {
                throw InvalidJson();
            }
            scalarLength++;
            Emit(value);
        }

        private void FinishScalar()
        {
            var keyword = Keyword(scalar);
            if (keyword.IsEmpty ? number is not (Number.Zero or Number.Integer or Number.Fraction or Number.Exponent) :
                scalarLength != keyword.Length)
                throw InvalidJson();
            scalar = '\0';
            CommitValue();
        }

        private void StartString(bool key)
        {
            readingEventType = observeEvents && !key && states.Count == 3 &&
                Current == State.FieldValue && fieldLength == 4 && fieldName.AsSpan(0, 4) is "type";
            quoted = true;
            field = key;
            fieldLength = 0;
            Emit('"');
            if (!Hidden)
                literal ??= new LiteralFilter(EscapeText);
        }

        private void ReadString(char value)
        {
            if (unicodeDigits > 0)
            {
                if (!Uri.IsHexDigit(value)) throw InvalidJson();
                codePoint = codePoint * 16 + Uri.FromHex(value);
                if (--unicodeDigits == 0) ReadDecoded((char)codePoint);
                return;
            }
            if (escaping)
            {
                escaping = false;
                if (value == 'u')
                {
                    unicodeDigits = 4;
                    codePoint = 0;
                }
                else
                {
                    ReadDecoded(value switch
                    {
                        '"' or '/' or '\\' => value,
                        'b' => '\b', 'f' => '\f', 'r' => '\r', 'n' => '\n', 't' => '\t',
                        _ => throw InvalidJson(),
                    });
                }
                return;
            }
            if (value == '\\')
            {
                escaping = true;
                return;
            }
            if (value == '"')
            {
                if (!Hidden)
                    literal!.Complete(true);
                Emit(value);
                quoted = false;
                if (field)
                {
                    sensitiveField = fieldLength <= fieldName.Length && IsCredentialName(fieldName.AsSpan(0, (int)fieldLength), includeBinaryFields: true);
                    Current = State.Colon;
                }
                else
                {
                    if (readingEventType)
                    {
                        if (eventType is not null || fieldLength > fieldName.Length)
                            throw InvalidJson();
                        eventType = new string(fieldName, 0, (int)fieldLength);
                    }
                    CommitValue();
                }
                return;
            }
            if (value < 32) throw InvalidJson();
            ReadDecoded(value);
        }

        private void ReadDecoded(char value)
        {
            if (field || readingEventType)
            {
                if (fieldLength < fieldName.Length)
                    fieldName[fieldLength] = value;
                fieldLength++;
            }
            if (!Hidden)
                literal!.Accept(value);
        }

        private void EscapeText(ReadOnlySpan<char> value)
        {
            Span<char> escaped = stackalloc char[6];
            var start = 0;
            for (var i = 0; i < value.Length; i++)
            {
                var current = value[i];
                if (current is not ('"' or '\\') && current >= 32 && !char.IsSurrogate(current))
                    continue;
                output(value[start..i]);
                escaped[0] = '\\';
                if (current is '"' or '\\')
                {
                    escaped[1] = current;
                    output(escaped[..2]);
                }
                else
                {
                    escaped[1] = 'u';
                    ((ushort)current).TryFormat(escaped[2..], out _, "x4", CultureInfo.InvariantCulture);
                    output(escaped);
                }
                start = i + 1;
            }
            output(value[start..]);
        }

        private void Close(char value)
        {
            Emit(value);
            states.RemoveAt(states.Count - 1);
            CommitValue();
        }

        private void CommitValue()
        {
            if (maskedValueDepth == states.Count)
                maskedValueDepth = -1;
            Current = Current switch
            {
                State.Value => State.Done,
                State.FieldValue => State.FieldEnd,
                State.ElementOrEnd or State.Element => State.ElementEnd,
                _ => throw InvalidJson(),
            };
        }

        private static FormatException InvalidJson() => new("Incomplete audit JSON.");
    }

    private sealed class SseFilter(WriteAuditText output) : ITextFilter
    {
        private const string DataPrefix = "data:";
        private const string DoneSentinel = "[DONE]";
        private readonly LiteralFilter otherLine = new(output);
        private readonly char[] sentinelPrefix = new char[DoneSentinel.Length];
        private ITextFilter? payload;
        private int prefixLength;
        private int sentinelLength;
        private bool dataLine;
        private bool other;
        private bool afterCr;

        public void Accept(char value)
        {
            if (afterCr && value == '\n')
            {
                WriteChar(output, value);
                afterCr = false;
                return;
            }
            afterCr = value == '\r';
            if (value is '\r' or '\n')
            {
                EndLine(value);
                return;
            }
            if (dataLine)
            {
                ReadData(value);
                return;
            }
            if (!other && value == DataPrefix[prefixLength])
            {
                if (++prefixLength == DataPrefix.Length)
                {
                    dataLine = true;
                    output(DataPrefix);
                }
                return;
            }
            if (!other)
            {
                foreach (var character in DataPrefix.AsSpan(0, prefixLength))
                    otherLine.Accept(character);
                other = true;
            }
            otherLine.Accept(value);
        }

        private void ReadData(char value)
        {
            if (payload is not null)
            {
                payload.Accept(value);
                return;
            }
            if (sentinelLength > 0 || value == '[')
            {
                sentinelPrefix[sentinelLength] = value;
                if (value == DoneSentinel[sentinelLength++])
                {
                    if (sentinelLength == DoneSentinel.Length)
                    {
                        output(DoneSentinel);
                        sentinelLength = 0;
                        payload = new LiteralFilter(output);
                    }
                    return;
                }
                payload = sentinelLength == 2 && value is not (' ' or '\t' or '{' or '[' or '"' or ']' or '-' or
                    >= '0' and <= '9' or 't' or 'f' or 'n') ? new LiteralFilter(output) : new JsonFilter(output);
                foreach (var character in sentinelPrefix.AsSpan(0, sentinelLength))
                    payload.Accept(character);
                sentinelLength = 0;
                return;
            }
            if (value is ' ' or '\t')
            {
                WriteChar(output, value);
                return;
            }
            payload = value == '{' ? new JsonFilter(output) : new LiteralFilter(output);
            payload.Accept(value);
        }

        private void EndLine(char newline)
        {
            if (dataLine)
            {
                if (sentinelLength != 0)
                {
                    payload = new LiteralFilter(output);
                    foreach (var character in sentinelPrefix.AsSpan(0, sentinelLength))
                        payload.Accept(character);
                    sentinelLength = 0;
                }
                if (payload is not null)
                    payload.Accept(newline);
                else WriteChar(output, newline);
            }
            else
            {
                if (!other && prefixLength == 0)
                {
                    payload?.Complete(true);
                    payload = null;
                }
                else if (!other)
                    output(DataPrefix.AsSpan(0, prefixLength));
                otherLine.Accept(newline);
            }
            dataLine = other = false;
            prefixLength = 0;
        }

        public void Complete(bool complete)
        {
            if (complete && sentinelLength != 0)
                output(sentinelPrefix.AsSpan(0, sentinelLength));
            if (complete && !dataLine && !other && prefixLength != 0)
                output(DataPrefix.AsSpan(0, prefixLength));
            payload?.Complete(complete);
            otherLine.Complete(complete);
        }
    }
}
