#requires -Version 7.4
param([string] $Operation)

try {
    if (-not ('Egakumi.FirewallCa.CertificateTool' -as [type])) {
        Add-Type -ErrorAction Stop -TypeDefinition @'
using System;
using System.Formats.Asn1;
using System.Globalization;
using System.Linq;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace Egakumi.FirewallCa
{
    public sealed class CertificateToolException : Exception
    {
        public CertificateToolException(string message) : base(message) { }
    }

    internal sealed class RemoteRsaSigner : X509SignatureGenerator
    {
        private readonly RSA publicKey;
        private readonly X509SignatureGenerator rsaFormat;
        private readonly Func<byte[], byte[]> signDigest;

        internal RemoteRsaSigner(RSA publicKey, Func<byte[], byte[]> signDigest)
        {
            this.publicKey = publicKey;
            this.signDigest = signDigest;
            rsaFormat = CreateForRSA(publicKey, RSASignaturePadding.Pkcs1);
        }

        protected override PublicKey BuildPublicKey() => rsaFormat.PublicKey;

        public override byte[] GetSignatureAlgorithmIdentifier(HashAlgorithmName hashAlgorithm) =>
            rsaFormat.GetSignatureAlgorithmIdentifier(hashAlgorithm);

        public override byte[] SignData(byte[] data, HashAlgorithmName hashAlgorithm)
        {
            if (hashAlgorithm != HashAlgorithmName.SHA256)
                throw new CertificateToolException("The signer requires SHA-256.");

            byte[] digest = SHA256.HashData(data);
            byte[] signature = signDigest(digest);
            if (!publicKey.VerifyHash(digest, signature, hashAlgorithm, RSASignaturePadding.Pkcs1))
                throw new CertificateToolException("The returned signature does not match the root key.");

            return signature;
        }
    }

    public static class CertificateTool
    {
        private const string TokenVariable = "EGAKUMI_FIREWALL_CA_VAULT_TOKEN";
        private static readonly string CommonNameOid = OidValue(2, 5, 4, 3);
        private static readonly string BasicConstraintsOid = OidValue(2, 5, 29, 19);
        private static readonly string KeyUsageOid = OidValue(2, 5, 29, 15);
        private static readonly string SubjectKeyIdentifierOid = OidValue(2, 5, 29, 14);
        private const string KeyVaultKeyPattern =
            @"\Ahttps://[a-z][a-z0-9-]{1,22}[a-z0-9]\.vault\.azure\.net/keys/[A-Za-z0-9-]{1,127}/[a-f0-9]{32}\z";

        private static string OidValue(params int[] arcs) => string.Join(".", arcs);

        public static string Run(string operation, string json, Func<byte[], byte[]> testSigner = null)
        {
            using var document = JsonDocument.Parse(json);
            JsonElement input = document.RootElement;
            if (input.ValueKind != JsonValueKind.Object)
                throw new CertificateToolException("The input must be a JSON object.");

            switch (operation)
            {
                case "root":
                case "intermediate":
                    string keyId = ReadString(input, "keyId");
                    if (!Regex.IsMatch(keyId, KeyVaultKeyPattern, RegexOptions.CultureInvariant))
                        throw new CertificateToolException("A versioned Azure Key Vault key URI is required.");

                    using (RSA rootKey = ReadPublicKey(input))
                    {
                        if (rootKey.KeySize < 4096)
                            throw new CertificateToolException("The signing key must be RSA 4096 bits or larger.");

                        var signer = new RemoteRsaSigner(rootKey, testSigner ?? (digest => SignInKeyVault(keyId, digest)));
                        DateTimeOffset now = DateTimeOffset.UtcNow;
                        using X509Certificate2 certificate = operation == "root"
                            ? CreateRoot(input, signer, now)
                            : CreateIntermediate(input, signer, now);
                        return JsonSerializer.Serialize(new { certificate = Convert.ToBase64String(certificate.RawData) });
                    }

                case "verify":
                    Verify(input);
                    return "{\"valid\":true}";

                default:
                    throw new CertificateToolException("The operation must be root, intermediate or verify.");
            }
        }

        private static X509Certificate2 CreateRoot(JsonElement input, RemoteRsaSigner signer, DateTimeOffset now)
        {
            string commonName = ReadCommonName(input);
            DateTimeOffset notAfter;
            if (input.TryGetProperty("notAfter", out _))
            {
                string rawNotAfter = ReadString(input, "notAfter");
                if (input.TryGetProperty("validityYears", out _) ||
                    !Regex.IsMatch(rawNotAfter, @"\A\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,7})?(Z|[+-]\d{2}:\d{2})\z") ||
                    !DateTimeOffset.TryParse(rawNotAfter, CultureInfo.InvariantCulture, DateTimeStyles.None, out notAfter) ||
                    notAfter <= now.AddDays(365))
                    throw new CertificateToolException("Use one root validity input with an expiry more than 365 days away.");
            }
            else
            {
                notAfter = now.AddYears(ReadInt(input, "validityYears", 5, 2, 100));
            }

            var subject = new X500DistinguishedName("CN=" + commonName);
            var request = new CertificateRequest(subject, signer.PublicKey, HashAlgorithmName.SHA256);
            AddCaExtensions(request, null);
            X509Certificate2 certificate = request.Create(subject, signer, now.AddMinutes(-5), notAfter, NewSerialNumber());
            CheckRoot(certificate, now);
            return certificate;
        }

        private static X509Certificate2 CreateIntermediate(JsonElement input, RemoteRsaSigner signer, DateTimeOffset now)
        {
            using X509Certificate2 root = ReadCertificate(input, "rootCertificate");
            CheckRoot(root, now);
            if (!PublicKeysMatch(root.PublicKey, signer.PublicKey))
                throw new CertificateToolException("The supplied root certificate does not match the signing key.");

            // LoadSigningRequest validates the signature. Default also avoids adopting requested extensions.
            CertificateRequest request = CertificateRequest.LoadSigningRequest(
                Convert.FromBase64String(ReadString(input, "csr")), HashAlgorithmName.SHA256,
                CertificateRequestLoadOptions.Default, RSASignaturePadding.Pkcs1);

            CheckCommonName(request.SubjectName, ReadCommonName(input));
            CheckRsaPublicKey(request.PublicKey, 4096);
            if (PublicKeysMatch(request.PublicKey, root.PublicKey))
                throw new CertificateToolException("The intermediate CA must have its own key.");

            request.CertificateExtensions.Clear();
            AddCaExtensions(request, root);

            DateTimeOffset notBefore = now.AddMinutes(-5);
            if (notBefore < root.NotBefore.ToUniversalTime())
                notBefore = root.NotBefore.ToUniversalTime();

            // X.509 validity is encoded with whole-second precision. Never shorten an
            // intermediate to fit an expiring root or silently accept a different profile.
            const int intermediateDays = 730;
            ReadInt(input, "validityDays", intermediateDays, intermediateDays, intermediateDays);
            DateTimeOffset issuedAt = DateTimeOffset.FromUnixTimeSeconds(now.ToUnixTimeSeconds());
            DateTimeOffset notAfter = issuedAt.AddDays(intermediateDays);
            if (notAfter > root.NotAfter.ToUniversalTime().AddSeconds(-1))
                throw new CertificateToolException("The root cannot cover a full 730-day intermediate CA.");

            X509Certificate2 certificate = request.Create(
                root.SubjectName, signer, notBefore, notAfter, NewSerialNumber());
            CheckIntermediate(root, certificate, issuedAt, intermediateDays);
            return certificate;
        }

        private static void Verify(JsonElement input)
        {
            using X509Certificate2 root = ReadCertificate(input, "rootCertificate");
            using X509Certificate2 certificate = ReadCertificate(input, "certificate");
            DateTimeOffset now = DateTimeOffset.UtcNow;
            CheckRoot(root, now);
            CheckIntermediate(root, certificate, now, ReadInt(input, "minimumRemainingDays", 365, 0, 36500));

            if (input.TryGetProperty("rootKey", out JsonElement pinned))
            {
                using RSA expectedRootKey = ReadPublicKey(pinned);
                using RSA certificateRootKey = root.PublicKey.GetRSAPublicKey();
                if (!expectedRootKey.ExportRSAPublicKey().SequenceEqual(certificateRootKey.ExportRSAPublicKey()))
                    throw new CertificateToolException("The root certificate does not match the pinned signing key.");
            }
            if (input.TryGetProperty("commonName", out _))
                CheckCommonName(certificate.SubjectName, ReadCommonName(input));
            if (input.TryGetProperty("csr", out _))
            {
                CertificateRequest request = CertificateRequest.LoadSigningRequest(
                    Convert.FromBase64String(ReadString(input, "csr")), HashAlgorithmName.SHA256,
                    CertificateRequestLoadOptions.Default, RSASignaturePadding.Pkcs1);
                if (!request.SubjectName.RawData.SequenceEqual(certificate.SubjectName.RawData) ||
                    !PublicKeysMatch(request.PublicKey, certificate.PublicKey))
                    throw new CertificateToolException("The certificate does not match the pinned signing request.");
            }
            if (input.TryGetProperty("modulus", out _) || input.TryGetProperty("exponent", out _))
            {
                using RSA key = ReadPublicKey(input);
                using RSA certificateKey = certificate.PublicKey.GetRSAPublicKey();
                if (!key.ExportRSAPublicKey().SequenceEqual(certificateKey.ExportRSAPublicKey()))
                    throw new CertificateToolException("The intermediate certificate does not match the supplied key.");
            }
        }

        private static void CheckRoot(X509Certificate2 certificate, DateTimeOffset now)
        {
            CheckCaExtensions(certificate, false);
            CheckRsaPublicKey(certificate.PublicKey, 2048);
            if (!certificate.SubjectName.RawData.SequenceEqual(certificate.IssuerName.RawData) ||
                certificate.NotBefore.ToUniversalTime() > now || certificate.NotAfter.ToUniversalTime() <= now)
                throw new CertificateToolException("A current, self-issued root CA certificate is required.");

            CheckSignature(certificate, certificate);
        }

        private static void CheckIntermediate(X509Certificate2 root, X509Certificate2 certificate,
            DateTimeOffset now, int minimumRemainingDays)
        {
            CheckCaExtensions(certificate, true);
            CheckRsaPublicKey(certificate.PublicKey, 4096);
            if (!certificate.IssuerName.RawData.SequenceEqual(root.SubjectName.RawData) ||
                PublicKeysMatch(certificate.PublicKey, root.PublicKey) ||
                certificate.NotBefore.ToUniversalTime() < root.NotBefore.ToUniversalTime() ||
                certificate.NotBefore.ToUniversalTime() > now ||
                certificate.NotAfter.ToUniversalTime() <= now ||
                certificate.NotAfter.ToUniversalTime() < now.AddDays(minimumRemainingDays) ||
                certificate.NotAfter.ToUniversalTime() > root.NotAfter.ToUniversalTime())
                throw new CertificateToolException("The intermediate CA issuer, public key or validity period is invalid.");

            CheckSignature(certificate, root);

            using var chain = new X509Chain();
            chain.ChainPolicy.TrustMode = X509ChainTrustMode.CustomRootTrust;
            chain.ChainPolicy.CustomTrustStore.Add(root);
            chain.ChainPolicy.DisableCertificateDownloads = true;
            chain.ChainPolicy.RevocationMode = X509RevocationMode.NoCheck;
            chain.ChainPolicy.VerificationTime = now.UtcDateTime;
            if (!chain.Build(certificate) || chain.ChainElements.Count != 2 ||
                !chain.ChainElements[1].Certificate.RawData.SequenceEqual(root.RawData))
                throw new CertificateToolException("The intermediate certificate does not chain to the supplied root CA.");
        }

        private static void CheckSignature(X509Certificate2 certificate, X509Certificate2 issuer)
        {
            var der = new AsnReader(certificate.RawData, AsnEncodingRules.DER);
            AsnReader signed = der.ReadSequence();
            ReadOnlyMemory<byte> tbs = signed.ReadEncodedValue();
            AsnReader algorithm = signed.ReadSequence();
            string algorithmOid = algorithm.ReadObjectIdentifier();
            if (algorithm.HasData)
                algorithm.ReadNull();
            algorithm.ThrowIfNotEmpty();

            byte[] signature = signed.ReadBitString(out int unusedBits);
            signed.ThrowIfNotEmpty();
            der.ThrowIfNotEmpty();
            HashAlgorithmName hash = algorithmOid switch
            {
                "1.2.840.113549.1.1.11" => HashAlgorithmName.SHA256,
                "1.2.840.113549.1.1.12" => HashAlgorithmName.SHA384,
                "1.2.840.113549.1.1.13" => HashAlgorithmName.SHA512,
                _ => throw new CertificateToolException("An RSA PKCS#1 SHA-2 certificate signature is required.")
            };
            using RSA issuerKey = issuer.GetRSAPublicKey();
            if (unusedBits != 0 || !issuerKey.VerifyData(tbs.Span, signature, hash, RSASignaturePadding.Pkcs1))
                throw new CertificateToolException("The CA certificate signature is invalid.");
        }

        private static void AddCaExtensions(CertificateRequest request, X509Certificate2 issuer)
        {
            bool intermediate = issuer != null;
            request.CertificateExtensions.Add(new X509BasicConstraintsExtension(true, true, intermediate ? 1 : 2, true));
            request.CertificateExtensions.Add(new X509KeyUsageExtension(
                X509KeyUsageFlags.KeyCertSign | X509KeyUsageFlags.CrlSign, true));
            request.CertificateExtensions.Add(new X509SubjectKeyIdentifierExtension(request.PublicKey, false));
            if (intermediate)
            {
                bool useKeyIdentifier = issuer.Extensions[SubjectKeyIdentifierOid] != null;
                request.CertificateExtensions.Add(X509AuthorityKeyIdentifierExtension.CreateFromCertificate(
                    issuer, useKeyIdentifier, !useKeyIdentifier));
            }
        }

        private static void CheckCaExtensions(X509Certificate2 certificate, bool intermediate)
        {
            var constraints = certificate.Extensions[BasicConstraintsOid] as X509BasicConstraintsExtension;
            var usage = certificate.Extensions[KeyUsageOid] as X509KeyUsageExtension;
            bool invalidPathLength = constraints == null || !constraints.HasPathLengthConstraint ||
                constraints.PathLengthConstraint != (intermediate ? 1 : 2);
            if (constraints == null || !constraints.Critical || !constraints.CertificateAuthority || invalidPathLength ||
                usage == null || !usage.Critical || (usage.KeyUsages & X509KeyUsageFlags.KeyCertSign) == 0)
                throw new CertificateToolException("The CA Basic Constraints or Key Usage is invalid.");
        }

        private static void CheckCommonName(X500DistinguishedName subject, string expected)
        {
            X500RelativeDistinguishedName[] components = subject.EnumerateRelativeDistinguishedNames().ToArray();
            if (components.Length != 1 || components[0].HasMultipleElements ||
                components[0].GetSingleElementType().Value != CommonNameOid ||
                !string.Equals(components[0].GetSingleElementValue(), expected, StringComparison.Ordinal))
                throw new CertificateToolException("The certificate request or certificate does not have the expected subject.");
        }

        private static RSA ReadPublicKey(JsonElement input) => RSA.Create(new RSAParameters
        {
            Modulus = FromBase64Url(ReadString(input, "modulus"), 2048),
            Exponent = FromBase64Url(ReadString(input, "exponent"), 16)
        });

        private static void CheckRsaPublicKey(PublicKey key, int minimumBits)
        {
            using RSA rsa = key.GetRSAPublicKey();
            if (rsa == null || rsa.KeySize < minimumBits)
                throw new CertificateToolException($"The CA key must be RSA {minimumBits} bits or larger.");
        }

        private static bool PublicKeysMatch(PublicKey first, PublicKey second)
        {
            using RSA firstKey = first.GetRSAPublicKey();
            using RSA secondKey = second.GetRSAPublicKey();
            return firstKey.ExportRSAPublicKey().SequenceEqual(secondKey.ExportRSAPublicKey());
        }

        private static X509Certificate2 ReadCertificate(JsonElement input, string name)
        {
            byte[] data = Convert.FromBase64String(ReadString(input, name));
            if (X509Certificate2.GetCertContentType(data) != X509ContentType.Cert)
                throw new CertificateToolException("An X.509 DER public certificate is required.");

            // The constructor also supports PowerShell 7.4, which uses .NET 8.
#pragma warning disable SYSLIB0057
            var certificate = new X509Certificate2(data);
#pragma warning restore SYSLIB0057
            if (certificate.RawData.SequenceEqual(data))
                return certificate;

            certificate.Dispose();
            throw new CertificateToolException("The input must contain exactly one DER certificate.");
        }

        private static byte[] NewSerialNumber()
        {
            byte[] serial = RandomNumberGenerator.GetBytes(16);
            serial[0] = (byte)((serial[0] & 0x7F) | 0x01);
            return serial;
        }

        private static byte[] SignInKeyVault(string keyId, byte[] digest)
        {
            string token = Environment.GetEnvironmentVariable(TokenVariable);
            Environment.SetEnvironmentVariable(TokenVariable, null);
            if (string.IsNullOrWhiteSpace(token))
                throw new CertificateToolException("The Key Vault token is missing.");

            using var handler = new HttpClientHandler { AllowAutoRedirect = false, UseCookies = false, UseProxy = false };
            using var client = new HttpClient(handler) { Timeout = TimeSpan.FromSeconds(30) };
            using var request = new HttpRequestMessage(HttpMethod.Post, keyId + "/sign?api-version=2025-07-01");
            request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", token);
            request.Content = new StringContent(JsonSerializer.Serialize(new
            {
                alg = "RS256",
                value = ToBase64Url(digest)
            }), Encoding.UTF8, "application/json");

            using HttpResponseMessage response = client.Send(request);
            if (!response.IsSuccessStatusCode)
                throw new CertificateToolException($"Key Vault rejected the signature request (HTTP {(int)response.StatusCode}).");

            using var body = JsonDocument.Parse(response.Content.ReadAsStream());
            if (!string.Equals(ReadString(body.RootElement, "kid"), keyId, StringComparison.Ordinal))
                throw new CertificateToolException("Key Vault returned a different signing key version.");
            return FromBase64Url(ReadString(body.RootElement, "value"), 1024);
        }

        private static string ReadCommonName(JsonElement input)
        {
            string commonName = ReadString(input, "commonName");
            if (commonName.Length > 64 || commonName != commonName.Trim() ||
                !Regex.IsMatch(commonName, @"\A[A-Za-z0-9 ._-]+\z", RegexOptions.CultureInvariant))
                throw new CertificateToolException("The common name must contain 1 to 64 supported characters.");
            return commonName;
        }

        private static string ReadString(JsonElement input, string name)
        {
            if (!input.TryGetProperty(name, out JsonElement value) || value.ValueKind != JsonValueKind.String ||
                string.IsNullOrEmpty(value.GetString()))
                throw new CertificateToolException($"The input must include a nonempty {name} string.");
            return value.GetString();
        }

        private static int ReadInt(JsonElement input, string name, int fallback, int min, int max)
        {
            if (!input.TryGetProperty(name, out JsonElement value))
                return fallback;
            if (value.ValueKind != JsonValueKind.Number || !value.TryGetInt32(out int number) || number < min || number > max)
                throw new CertificateToolException($"The {name} input must be an integer from {min} to {max}.");
            return number;
        }

        private static string ToBase64Url(byte[] data) =>
            Convert.ToBase64String(data).TrimEnd('=').Replace('+', '-').Replace('/', '_');

        private static byte[] FromBase64Url(string value, int maxLength)
        {
            if (value.Length > maxLength || !Regex.IsMatch(value, @"\A[A-Za-z0-9_-]+\z"))
                throw new CertificateToolException("An unpadded base64url value is required.");
            string padded = value.Replace('-', '+').Replace('_', '/').PadRight((value.Length + 3) / 4 * 4, '=');
            return Convert.FromBase64String(padded);
        }
    }
}
'@
    }

    if ($MyInvocation.InvocationName -ne '.') {
        [Console]::Out.WriteLine([Egakumi.FirewallCa.CertificateTool]::Run($Operation, [Console]::In.ReadToEnd()))
    }
} catch {
    $errorCause = $_.Exception.GetBaseException()
    if ($errorCause.GetType().FullName -eq 'Egakumi.FirewallCa.CertificateToolException') {
        [Console]::Error.WriteLine($errorCause.Message)
    } else {
        [Console]::Error.WriteLine('Firewall CA cryptography failed.')
    }
    exit 1
}
