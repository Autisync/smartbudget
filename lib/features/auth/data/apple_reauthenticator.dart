import 'package:flutter/foundation.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:sign_in_with_apple/sign_in_with_apple.dart';

/// The user dismissed the Apple confirmation sheet.
class AppleReauthCancelled implements Exception {
  const AppleReauthCancelled();
}

/// Asks the user to re-confirm with Sign in with Apple and returns the fresh
/// one-time authorization code, or null where native Apple sign-in isn't
/// available (Android, web). Throws [AppleReauthCancelled] if the user backs
/// out; other failures propagate.
///
/// Used before account deletion so the server can revoke the user's Apple
/// tokens (App Store guideline 5.1.1(v)).
typedef AppleReauthenticator = Future<String?> Function();

final appleReauthenticatorProvider =
    Provider<AppleReauthenticator>((ref) => _reauthenticateWithApple);

Future<String?> _reauthenticateWithApple() async {
  final native = !kIsWeb &&
      (defaultTargetPlatform == TargetPlatform.iOS ||
          defaultTargetPlatform == TargetPlatform.macOS);
  if (!native || !await SignInWithApple.isAvailable()) return null;
  try {
    final credential =
        await SignInWithApple.getAppleIDCredential(scopes: const []);
    return credential.authorizationCode;
  } on SignInWithAppleAuthorizationException catch (e) {
    if (e.code == AuthorizationErrorCode.canceled) {
      throw const AppleReauthCancelled();
    }
    rethrow;
  }
}
