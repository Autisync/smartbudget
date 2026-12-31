// App Store guideline 5.1.1(v): in-app account deletion.
//
// Unit cover: AppDatabase.deleteAllLocalData and SessionController
// .deleteAccount (success wipes local data and signs out; a failed server call
// leaves the session and local data untouched).
// Feature cover: the Settings screen's "Delete account" flow end-to-end
// (confirm dialog, cancel, success → /login, failure → error toast), and the
// removal of the "Coming soon" placeholder tiles that App Review rejects.
import 'package:dio/dio.dart';
import 'package:drift/drift.dart' show Value;
import 'package:drift/native.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:go_router/go_router.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:smartbudget/core/providers/core_providers.dart';
import 'package:smartbudget/core/services/biometric_auth_service.dart';
import 'package:smartbudget/core/services/security_service.dart';
import 'package:smartbudget/data/datasources/local/app_database.dart' as db;
import 'package:smartbudget/data/models/tables.dart' show AccountType;
import 'package:smartbudget/features/auth/data/apple_reauthenticator.dart';
import 'package:smartbudget/features/auth/data/models/auth_models.dart';
import 'package:smartbudget/features/auth/domain/entities/auth_user.dart';
import 'package:smartbudget/features/auth/domain/repositories/auth_repository.dart';
import 'package:smartbudget/features/auth/presentation/providers/session_provider.dart';
import 'package:smartbudget/features/settings/presentation/screens/settings_screen.dart';
import 'package:smartbudget/l10n/app_localizations.dart';

class _FakeRepo implements AuthRepository {
  _FakeRepo({this.fail = false});

  final bool fail;
  int deleteCalls = 0;
  String? lastAppleCode;

  @override
  Future<void> deleteAccount({String? appleAuthorizationCode}) async {
    deleteCalls++;
    lastAppleCode = appleAuthorizationCode;
    if (fail) {
      throw DioException(
        requestOptions: RequestOptions(path: '/api/v1/auth/me'),
        type: DioExceptionType.connectionError,
      );
    }
  }

  @override
  dynamic noSuchMethod(Invocation invocation) =>
      throw UnimplementedError('${invocation.memberName} not faked');
}

class _FakeBiometric implements BiometricAuthService {
  bool? lastEnabled;

  @override
  Future<void> setBiometricEnabled(bool enabled) async => lastEnabled = enabled;

  @override
  Future<bool> isBiometricEnabled() async => false;

  @override
  dynamic noSuchMethod(Invocation invocation) =>
      throw UnimplementedError('${invocation.memberName} not faked');
}

class _FakeSecurity implements SecurityService {
  @override
  dynamic noSuchMethod(Invocation invocation) =>
      throw UnimplementedError('${invocation.memberName} not faked');
}

class _Harness {
  _Harness({bool fail = false, bool appleLinked = false})
      : repo = _FakeRepo(fail: fail) {
    controller = SessionController(
      repository: repo,
      biometricAuthService: biometric,
      securityService: _FakeSecurity(),
      wipeLocalData: () async => wipeCalls++,
    );
    controller.state = SessionState(
      initializing: false,
      authenticated: true,
      localUnlockRequired: false,
      user: AuthUser(
        id: 'u1',
        email: 'a@b.com',
        firstName: 'A',
        lastName: 'B',
        isActive: true,
        isVerified: true,
        appleLinked: appleLinked,
      ),
    );
  }

  final _FakeRepo repo;
  final _FakeBiometric biometric = _FakeBiometric();
  late final SessionController controller;
  int wipeCalls = 0;
}

void main() {
  group('AuthUserModel.appleLinked', () {
    test('parses apple_linked and survives the offline cache round trip', () {
      final model = AuthUserModel.fromJson(const {
        'id': 'u1',
        'email': 'a@b.com',
        'first_name': 'A',
        'last_name': 'B',
        'is_active': true,
        'is_verified': true,
        'apple_linked': true,
      });
      expect(model.appleLinked, isTrue);
      expect(
        AuthUserModel.fromStorageJson(model.toStorageJson()).appleLinked,
        isTrue,
      );
      expect(AuthUserModel.fromEntity(model).appleLinked, isTrue);
    });

    test('defaults to false for older servers and cached snapshots', () {
      final model = AuthUserModel.fromJson(const {'id': 'u1', 'email': 'a@b.com'});
      expect(model.appleLinked, isFalse);
    });
  });

  group('AppDatabase.deleteAllLocalData', () {
    test('erases every table but keeps the schema usable', () async {
      final database = db.AppDatabase.forTesting(NativeDatabase.memory());
      addTearDown(database.close);

      await database.insertAccount(db.AccountsCompanion.insert(
        id: const Value('acct_cash'),
        name: 'Cash',
        type: AccountType.cash,
        currency: 'USD',
      ));
      expect(await database.select(database.accounts).get(), hasLength(1));

      await database.deleteAllLocalData();

      for (final table in database.allTables) {
        expect(await database.select(table).get(), isEmpty,
            reason: '${table.actualTableName} should be empty');
      }

      // Still writable afterwards (fresh start, no reinstall needed).
      await database.insertAccount(db.AccountsCompanion.insert(
        id: const Value('acct_new'),
        name: 'New',
        type: AccountType.cash,
        currency: 'USD',
      ));
      expect(await database.select(database.accounts).get(), hasLength(1));
    });
  });

  group('SessionController.deleteAccount', () {
    test('success: deletes on server, wipes local data, signs out', () async {
      final h = _Harness();
      final ok = await h.controller.deleteAccount();

      expect(ok, isTrue);
      expect(h.repo.deleteCalls, 1);
      expect(h.wipeCalls, 1);
      expect(h.biometric.lastEnabled, isFalse);
      expect(h.controller.state.authenticated, isFalse);
    });

    test('server failure: keeps session and local data, sets an error',
        () async {
      final h = _Harness(fail: true);
      final ok = await h.controller.deleteAccount();

      expect(ok, isFalse);
      expect(h.wipeCalls, 0);
      expect(h.biometric.lastEnabled, isNull);
      expect(h.controller.state.authenticated, isTrue);
      expect(h.controller.state.errorMessage, isNotNull);
    });
  });

  group('Settings screen', () {
    Future<void> pumpSettings(
      WidgetTester tester,
      _Harness h, {
      AppleReauthenticator? appleReauth,
    }) async {
      tester.view.physicalSize = const Size(400, 3400);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);

      SharedPreferences.setMockInitialValues({});
      final prefs = await SharedPreferences.getInstance();
      final memDb = db.AppDatabase.forTesting(NativeDatabase.memory());
      addTearDown(memDb.close);
      final router = GoRouter(
        routes: [
          GoRoute(path: '/', builder: (_, __) => const SettingsScreen()),
          GoRoute(
            path: '/login',
            builder: (_, __) => const Scaffold(body: Text('LOGIN PAGE')),
          ),
        ],
      );

      await tester.pumpWidget(
        ProviderScope(
          overrides: [
            sharedPreferencesProvider.overrideWithValue(prefs),
            databaseProvider.overrideWithValue(memDb),
            sessionControllerProvider.overrideWith((ref) => h.controller),
            appleReauthenticatorProvider.overrideWithValue(
              appleReauth ??
                  () async => fail('Apple re-auth must not run for this user'),
            ),
          ],
          child: MaterialApp.router(
            routerConfig: router,
            localizationsDelegates: AppLocalizations.localizationsDelegates,
            supportedLocales: AppLocalizations.supportedLocales,
          ),
        ),
      );
      await tester.pump(const Duration(seconds: 1));
    }

    Future<void> openDeleteDialog(WidgetTester tester) async {
      final button = find.byKey(const Key('settings-delete-account'));
      await tester.ensureVisible(button);
      await tester.tap(button);
      await tester.pumpAndSettle();
      expect(find.text('Delete your account?'), findsOneWidget);
    }

    testWidgets('no "Coming soon" placeholder tiles remain', (tester) async {
      await pumpSettings(tester, _Harness());
      expect(find.text('Coming soon'), findsNothing);
      expect(find.text('Debt Management'), findsNothing);
      expect(find.text('AI Budget Coach'), findsNothing);
      expect(find.text('Tell a friend'), findsNothing);
      expect(find.text('Delete account'), findsOneWidget);
    });

    testWidgets('cancel leaves the account alone', (tester) async {
      final h = _Harness();
      await pumpSettings(tester, h);
      await openDeleteDialog(tester);

      await tester.tap(find.text('Cancel'));
      await tester.pumpAndSettle();

      expect(h.repo.deleteCalls, 0);
      expect(find.text('Delete your account?'), findsNothing);
    });

    testWidgets('confirm deletes the account and returns to sign-in',
        (tester) async {
      final h = _Harness();
      await pumpSettings(tester, h);
      await openDeleteDialog(tester);

      await tester
          .tap(find.byKey(const Key('settings-delete-account-confirm')));
      await tester.pump();
      await tester.pump(const Duration(milliseconds: 500));

      expect(h.repo.deleteCalls, 1);
      expect(h.wipeCalls, 1);
      expect(find.text('LOGIN PAGE'), findsOneWidget);

      await tester.pump(const Duration(seconds: 8));
    });

    testWidgets('server failure shows an error and stays on Settings',
        (tester) async {
      final h = _Harness(fail: true);
      await pumpSettings(tester, h);
      await openDeleteDialog(tester);

      await tester
          .tap(find.byKey(const Key('settings-delete-account-confirm')));
      await tester.pump();
      await tester.pump(const Duration(milliseconds: 500));

      expect(h.repo.deleteCalls, 1);
      expect(h.wipeCalls, 0);
      expect(find.text('LOGIN PAGE'), findsNothing);
      expect(find.byKey(const Key('settings-delete-account')), findsOneWidget);

      await tester.pump(const Duration(seconds: 8));
    });

    group('Sign in with Apple account', () {
      Future<void> confirm(WidgetTester tester) async {
        await tester
            .tap(find.byKey(const Key('settings-delete-account-confirm')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 500));
      }

      testWidgets('re-confirms with Apple and sends the code', (tester) async {
        final h = _Harness(appleLinked: true);
        var reauthCalls = 0;
        await pumpSettings(tester, h, appleReauth: () async {
          reauthCalls++;
          return 'fresh-apple-code';
        });
        await openDeleteDialog(tester);
        expect(find.textContaining('confirm with Apple'), findsOneWidget);

        await confirm(tester);

        expect(reauthCalls, 1);
        expect(h.repo.deleteCalls, 1);
        expect(h.repo.lastAppleCode, 'fresh-apple-code');
        expect(find.text('LOGIN PAGE'), findsOneWidget);
        await tester.pump(const Duration(seconds: 8));
      });

      testWidgets('backing out of Apple\'s sheet cancels deletion',
          (tester) async {
        final h = _Harness(appleLinked: true);
        await pumpSettings(tester, h,
            appleReauth: () async => throw const AppleReauthCancelled());
        await openDeleteDialog(tester);
        await confirm(tester);

        expect(h.repo.deleteCalls, 0);
        expect(find.text('LOGIN PAGE'), findsNothing);
        expect(find.text("Couldn't confirm with Apple. Try again."),
            findsNothing);
      });

      testWidgets('an Apple failure shows an error and keeps the account',
          (tester) async {
        final h = _Harness(appleLinked: true);
        await pumpSettings(tester, h,
            appleReauth: () async => throw Exception('apple failed'));
        await openDeleteDialog(tester);
        await confirm(tester);

        expect(h.repo.deleteCalls, 0);
        expect(find.text("Couldn't confirm with Apple. Try again."),
            findsOneWidget);
        await tester.pump(const Duration(seconds: 8));
      });

      testWidgets('where Apple sign-in is unavailable, deletes without a code',
          (tester) async {
        final h = _Harness(appleLinked: true);
        await pumpSettings(tester, h, appleReauth: () async => null);
        await openDeleteDialog(tester);
        await confirm(tester);

        expect(h.repo.deleteCalls, 1);
        expect(h.repo.lastAppleCode, isNull);
        await tester.pump(const Duration(seconds: 8));
      });
    });
  });
}
