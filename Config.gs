/**
 * Receipt Scraper Configuration
 * All settings are centralized here for easy management
 * Timezone note: All dates use script timezone (check File > Project settings in Apps Script editor)
 */

const CONFIG = {
  // Google Drive settings
  drive: {
    // REQUIRED: Your Google Drive folder ID where receipts will be saved
    // To find: Open the folder in Drive, the ID is in the URL after /folders/
    baseFolderId: 'YOUR_GOOGLE_DRIVE_FOLDER_ID',

    // Create year-based subfolders (e.g., 2026/, 2027/)
    createYearFolders: true,

    // Allowed file types for receipt attachments
    allowedFileTypes: [
      'application/pdf'
    ]
  },

  // Email filtering and processing settings
  email: {
    // Gmail labels to filter (OR logic - matches any of these labels)
    // Example: ['receipts', 'invoices']
    labels: ['חשבוניות', 'חשבוניות/תרומות'],

    // Email senders to filter (OR logic - matches any of these)
    // Can use full email or @domain format
    // Example: ['noreply@amazon.com', '@uber.com', '@doordash.com']
    senders: [
      '@iec.co.il',
      '@meiavivim.co.il'
    ],

    // Subject line keywords to filter (OR logic - matches any)
    // Example: ['receipt', 'invoice', 'order confirmation']
    subjectKeywords: [
      'חשבון',
      'invoice',
      'order confirmation'
    ],

    // Maximum number of email threads to process per run (quota safety)
    maxThreadsPerRun: 50,

    // Mark processed emails with a label to avoid reprocessing
    markAsProcessed: true,
    processedLabel: 'receipts/processed',

    // Time range configuration
    // Filter emails by date to process only recent receipts
    timeRange: {
      // Enable/disable time filtering (set to false to process all emails)
      enabled: true,

      // Number of days to look back from today
      // Examples: 7 (last week), 30 (last month), 90 (last quarter)
      daysBack: 30,

      // Optional: Override with specific date range (format: YYYY/MM/DD)
      // If set, these take precedence over daysBack
      // Example: Process all emails from 2025 tax year
      //   startDate: '2025/01/01',
      //   endDate: '2025/12/31'
      startDate: null,
      endDate: null
    }
  },

  // Filename generation settings
  naming: {
    // Template for generated filenames
    // Available placeholders:
    //   {YYYY} - 4-digit year
    //   {MM} - 2-digit month
    //   {DD} - 2-digit day
    //   {SENDER} - Email sender (domain or full email)
    //   {SUBJECT} - Email subject line
    // Example: '{YYYY}-{MM}-{DD}-{SENDER}-{SUBJECT}.pdf'
    template: '{YYYY}-{MM}-{SENDER}-{SUBJECT}.pdf',

    // Maximum filename length (including extension)
    maxLength: 100,

    // Pattern to remove invalid characters from filenames
    sanitizePattern: /[^a-zA-Z0-9-_. ]/g,

    // Extract domain from sender email (true) or use full email (false)
    // Example: true = 'amazon.com', false = 'noreply@amazon.com'
    senderDomain: true
  },

  // Error handling settings
  errors: {
    // Send email notifications when errors occur
    sendNotifications: true,

    // REQUIRED: Email address to receive error notifications
    notificationEmail: 'you@example.com',

    // Skip failed emails and continue processing (recommended)
    skipFailedEmails: true,

    // Stop processing if this many consecutive errors occur (circuit breaker)
    maxConsecutiveErrors: 10
  },

  // Processing behavior settings
  processing: {
    // Check for duplicate filenames before saving
    duplicateCheck: true,

    // Strategy when duplicate found: 'skip' or 'rename'
    // 'skip' = don't save duplicate
    // 'rename' = append number to filename (e.g., filename-2.pdf)
    duplicateStrategy: 'skip'
  },

  // Custom extraction settings
  // For emails that don't have attachments but contain URLs to receipts
  customExtraction: {
    // Enable custom extraction for emails without attachments
    enabled: true,

    // Sender-specific extraction rules
    // Each rule specifies how to extract receipts from specific senders
    rules: [
      {
        // Match emails from this sender (can use partial match like '@domain.com')
        sender: '@meiavivim.co.il',

        // Extraction method: 'url-to-api' (extract URL, then call API)
        method: 'url-to-api',

        // URL pattern to find in email body (regex)
        // The URL is base64 encoded in webversion.net redirect, so we look for that
        urlPattern: 'https://webversion\\.net/[^"\']*\\?lstr=([A-Za-z0-9+/=]+)',

        // API endpoint template (use {UUID} placeholder)
        apiEndpoint: 'https://mei-avivim.digitalnow.co.il/api/getInvoicePDF?UUID={UUID}',

        // Expected content type of the downloaded file
        expectedContentType: 'application/pdf',

        // Friendly name for logging
        name: 'Mei Avivim Invoice',

        // Special flag: this URL needs base64 decoding
        requiresBase64Decode: true
      }

      // Add more rules for other senders here
      // Example for a different company:
      // {
      //   sender: '@example.com',
      //   method: 'url-to-pdf',
      //   urlPattern: 'https://example\\.com/receipt/([0-9]+)',
      //   apiEndpoint: 'https://example.com/api/pdf/{UUID}',
      //   expectedContentType: 'application/pdf',
      //   name: 'Example Company Receipt'
      // }
    ]
  }
};
