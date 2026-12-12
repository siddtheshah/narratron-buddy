import NarratronKit
import SwiftUI

struct AuthView: View {
    @Bindable var sessionStore: NarratronSessionStore

    @State private var isRegisterMode = false
    @State private var usernameOrEmail = ""
    @State private var email = ""
    @State private var password = ""
    @State private var ageAttested = false
    #if DEBUG
    @State private var showServerSettings = false
    @State private var serverInput = ""
    #endif
    @State private var isSubmitting = false
    @State private var infoMessage: String?

    var body: some View {
        NavigationStack {
            ZStack {
                NarratronTheme.backgroundGradient
                ScrollView {
                    VStack(spacing: 20) {
                        headerSection
                        modePicker
                        credentialsCard
                        #if DEBUG
                        if sessionStore.testingUseLocal {
                            localAutoLoginButton
                        }
                        serverCard
                        #endif
                        HStack(spacing: 12) {
                            Link("Privacy Policy", destination: ServerEnvironment.production.privacyPolicyURL)
                            Text("·")
                                .foregroundStyle(NarratronTheme.textMuted)
                                .accessibilityHidden(true)
                            Link("Terms of Use", destination: ServerEnvironment.production.termsOfUseURL)
                            Text("·")
                                .foregroundStyle(NarratronTheme.textMuted)
                                .accessibilityHidden(true)
                            Link("Support", destination: ServerEnvironment.production.supportURL)
                        }
                        .font(.footnote)
                        .foregroundStyle(NarratronTheme.textMuted)
                    }
                    .padding(20)
                }
            }
            .navigationBarHidden(true)
            #if DEBUG
            .onAppear {
                serverInput = sessionStore.environment.baseURL.absoluteString
            }
            #endif
        }
    }

    private var headerSection: some View {
        VStack(spacing: 8) {
            Image(systemName: "waveform.circle.fill")
                .font(.system(size: 56))
                .foregroundStyle(NarratronTheme.brandGradient)
            Text("Narratron Mobile")
                .font(.title.bold())
                .foregroundStyle(NarratronTheme.brandGradient)
            Text("Native iOS Remote, Live Voice & Stage Mirror")
                .font(.subheadline)
                .foregroundStyle(NarratronTheme.textMuted)
        }
        .padding(.top, 24)
    }

    private var modePicker: some View {
        Picker("Account Action", selection: $isRegisterMode) {
            Text("Sign In").tag(false)
            Text("Create Account").tag(true)
        }
        .pickerStyle(.segmented)
    }

    private var credentialsCard: some View {
        VStack(spacing: 12) {
            TextField(isRegisterMode ? "Username" : "Username or Email", text: $usernameOrEmail)
                .textInputAutocapitalization(.never)
                .autocorrectionDisabled()
                .textFieldStyle(.roundedBorder)

            if isRegisterMode {
                Text("Usernames cannot be changed later, but display names can be.")
                    .font(.caption)
                    .foregroundStyle(NarratronTheme.textMuted)
                    .frame(maxWidth: .infinity, alignment: .leading)

                TextField("Email", text: $email)
                    .keyboardType(.emailAddress)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                    .textFieldStyle(.roundedBorder)
            }

            SecureField("Password", text: $password)
                .textFieldStyle(.roundedBorder)

            if isRegisterMode {
                Toggle("I confirm I am at least 13 years old", isOn: $ageAttested)
                    .font(.footnote)
                    .foregroundStyle(NarratronTheme.textPrimary)
            }

            if let error = sessionStore.errorMessage {
                Text(error)
                    .font(.footnote)
                    .foregroundStyle(NarratronTheme.dangerAccent)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }

            if let infoMessage {
                Text(infoMessage)
                    .font(.footnote)
                    .foregroundStyle(NarratronTheme.collabAccent)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }

            Button {
                submit()
            } label: {
                HStack {
                    if isSubmitting {
                        ProgressView().tint(.black)
                    }
                    Text(isRegisterMode ? "Create Account" : "Sign In")
                        .font(.headline)
                }
                .frame(maxWidth: .infinity)
                .padding(.vertical, 12)
            }
            .buttonStyle(.borderedProminent)
            .tint(NarratronTheme.goldAccent)
            .foregroundStyle(.black)
            .disabled(isSubmitting || usernameOrEmail.isEmpty || password.isEmpty || (isRegisterMode && (!ageAttested || email.isEmpty)))

            if !isRegisterMode {
                Button("Forgot password?") {
                    Task { await requestPasswordReset() }
                }
                .font(.footnote)
                .foregroundStyle(NarratronTheme.textMuted)
                .disabled(usernameOrEmail.trimmingCharacters(in: .whitespaces).isEmpty)
            }
        }
        .narratronCard()
    }

    #if DEBUG
    private var localAutoLoginButton: some View {
        Button {
            Task {
                isSubmitting = true
                _ = await sessionStore.autoLoginLocal()
                isSubmitting = false
            }
        } label: {
            Label("Quick Sign In as localtest", systemImage: "bolt.fill")
                .frame(maxWidth: .infinity)
                .padding(.vertical, 10)
        }
        .buttonStyle(.bordered)
        .tint(NarratronTheme.collabAccent)
    }

    private var serverCard: some View {
        DisclosureGroup("Server: \(sessionStore.environment.baseURL.absoluteString)", isExpanded: $showServerSettings) {
            VStack(spacing: 10) {
                TextField("https://narratron.app or http://127.0.0.1:8000", text: $serverInput)
                    .keyboardType(.URL)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                    .textFieldStyle(.roundedBorder)

                HStack(spacing: 8) {
                    Button("Production") {
                        serverInput = ServerEnvironment.production.baseURL.absoluteString
                        Task {
                            _ = await sessionStore.setServer(rawOrigin: serverInput)
                            serverInput = sessionStore.environment.baseURL.absoluteString
                        }
                    }
                    .buttonStyle(.bordered)

                    Button("Localhost") {
                        serverInput = ServerEnvironment.localDefault.baseURL.absoluteString
                        Task {
                            _ = await sessionStore.setServer(rawOrigin: serverInput)
                            serverInput = sessionStore.environment.baseURL.absoluteString
                        }
                    }
                    .buttonStyle(.bordered)

                    Button("Apply") {
                        Task {
                            if await sessionStore.setServer(rawOrigin: serverInput) {
                                serverInput = sessionStore.environment.baseURL.absoluteString
                            }
                        }
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(NarratronTheme.musicAccent)
                    .foregroundStyle(.black)
                }
            }
            .padding(.top, 8)
        }
        .font(.footnote.weight(.medium))
        .foregroundStyle(NarratronTheme.textMuted)
        .narratronCard()
    }
    #endif

    private func submit() {
        isSubmitting = true
        infoMessage = nil
        Task {
            if isRegisterMode {
                _ = await sessionStore.register(
                    username: usernameOrEmail.trimmingCharacters(in: .whitespacesAndNewlines),
                    email: email.trimmingCharacters(in: .whitespacesAndNewlines),
                    password: password,
                    ageAttested: ageAttested
                )
            } else {
                _ = await sessionStore.login(
                    usernameOrEmail: usernameOrEmail.trimmingCharacters(in: .whitespacesAndNewlines),
                    password: password
                )
            }
            isSubmitting = false
        }
    }

    private func requestPasswordReset() async {
        do {
            let response = try await sessionStore.apiClient.forgotPassword(
                usernameOrEmail: usernameOrEmail.trimmingCharacters(in: .whitespacesAndNewlines)
            )
            infoMessage = response.message
        } catch {
            sessionStore.errorMessage = error.localizedDescription
        }
    }
}
