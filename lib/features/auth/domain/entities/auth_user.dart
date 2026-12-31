class AuthUser {
  const AuthUser({
    required this.id,
    required this.email,
    required this.firstName,
    required this.lastName,
    required this.isActive,
    required this.isVerified,
    this.appleLinked = false,
  });

  final String id;
  final String email;
  final String firstName;
  final String lastName;
  final bool isActive;
  final bool isVerified;

  /// Linked to a Sign in with Apple identity. Account deletion then asks the
  /// user to re-confirm with Apple so the server can revoke Apple's tokens.
  final bool appleLinked;
}




