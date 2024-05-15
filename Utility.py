import requests
import configparser
import os
import base64

class Utilities:
    CONVERSION_FACTORS = {
        'oz': 1,
        'lb': 16,
        'gal': 128,
        'gallon': 1,
        'liter': 33.814,
        'kg': 56.323,
        'pt': 16,  # 1 pint = 16 oz
        'qt': 32,  # 1 quart = 32 oz
        'ft': 1,
    }
    
    def __init__(self, config_file=None):
        if not config_file:
            self.config = configparser.ConfigParser()
            self.config.read(self.find_file('config.ini'))
        else:
            self.config = configparser.ConfigParser()
            self.config.read(config_file)
    
    # Config Handler
    def get_config(self, section, key):
        return self.config.get(section, key)

    # File Handler
    def read_file(self, filename):
        with open(filename, 'r') as f:
            content = f.read()
        return content

    def write_to_file(self, filename, data):
        with open(filename, 'w') as f:
            f.write(data)
        return True

    def ensure_directory_exists(self, directory):
        """
        Checks if a directory exists. If it doesn't, it creates it.

        Args:
            directory (str): The path to the directory to check.
        """
        if not os.path.isabs(directory):  # Check if the path is absolute
            directory = os.path.join(os.path.dirname(__file__), directory)  # Join the current working directory with the folder name

        if not os.path.exists(directory):
            try:
                os.makedirs(directory)
            except OSError as e:
                print(f"Error creating directory: {e}")
                return False
        return directory

    def find_file(self, file_name):
        """
        Finds and returns the absolute path of a file in the same directory as this script.

        Args:
            file_name (str): The name of the file to search for.

        Returns:
            str: The absolute path of the file or None if no such file was found.
        """
        dir_path = os.path.dirname(os.path.realpath(__file__))
        file_path = os.path.join(dir_path, file_name)
        if os.path.isfile(file_path):
            return file_path
        else:
            return None

    # Rest Handler
    def rest_get(self, config_stanza, endpoint, params=None, headers=None):
        base_url = self.get_config(config_stanza, 'base_url')
        url = f"{base_url}{endpoint}"
        response = requests.get(url, params=params, headers=headers)
        return response.json()

    def rest_post(self, config_stanza, endpoint, data, headers=None):
        base_url = self.get_config(config_stanza, 'base_url')
        url = f"{base_url}{endpoint}"
        response = requests.post(url, data=data, headers=headers)
        return response.json()

    # Exception Handling
    def handle_request_exception(self, exception):
        if isinstance(exception, requests.exceptions.HTTPError):
            print(f"HTTP Error: {exception}")
        elif isinstance(exception, requests.exceptions.ConnectionError):
            print(f"Error Connecting: {exception}")
        elif isinstance(exception, requests.exceptions.Timeout):
            print(f"Timeout Error: {exception}")
        elif isinstance(exception, requests.exceptions.RequestException):
            print(f"Something went wrong: {exception}")
        else:
            print(f"An unexpected error occurred: {exception}")

    def get_access_token(self, config_stanza):
        """
        Get an access token from the API.

        :param config_stanza: The stanza in the configuration file that contains all necessary parameters.
        :return: A dictionary containing the response from the Kroger API.
        """

        # retrieve client_id and client_secret
        client_id = self.get_config(config_stanza, 'client_id')
        client_secret = self.get_config(config_stanza, 'client_secret')

        # encode client_id and client_secret
        auth_str = f'{client_id}:{client_secret}'
        encoded_auth = base64.b64encode(auth_str.encode()).decode()

        # create headers
        headers = {
            'Content-Type': 'application/x-www-form-urlencoded',
            'Authorization': f'Basic {encoded_auth}',
        }

        # retrieve scope
        scope = self.get_config(config_stanza, 'scope')

        # create body
        body = {
            'grant_type': 'client_credentials',
            'scope': scope,
        }

        max_attempts = 3
        attempts = 0
        while attempts < max_attempts:
            try:
                # send request
                endpoint = self.get_config(config_stanza, 'token_endpoint')
                response = self.rest_post(config_stanza, endpoint, data=body, headers=headers)
                return response
            except Exception as e:
                self.handle_request_exception(e)

            # check for "invalid_token" error
            if response.status_code == 401:
                err_data = response.json()
                if err_data.get('error') == 'invalid_token':
                    print("The access token is invalid or has expired")
                    # handle error (e.g., by refreshing the token)
                    # ...
                else:
                    print("Unexpected error:", err_data)
                    break

            attempts += 1

        # if all attempts fail, raise an exception
        response.raise_for_status()

    def convert_size(self, size_str):
        """
        Calculates the price per size for a given price and size.

        Args:
            size (str): The size of the item.

        Returns:
            float: The price per size.
        """
        size_parts = size_str.split()
        if len(size_parts) == 2:
            if 'ct' in size_parts or 'pk' in size_parts or 'in' in size_parts:
                size_int = int(size_parts[0])
            else:
                size_int = float(size_parts[0]) * Utilities.CONVERSION_FACTORS[size_parts[1].lower()]
        else:
            size_int = int(size_parts[0])
        return size_int

    def parse_size(self, size):
        """
        Parses a size string into a list of sizes.

        Args:
            size (str): The size string to parse.

        Returns:
            list: A list of sizes.
        """
        size_list = []
        if " " in size:
            space_split_list = size.split()
            if '/' in space_split_list[0]:
                fraction_parts = space_split_list[0].split('/')
                decimal_value = float(fraction_parts[0]) / float(fraction_parts[1])
                size_list.append(str(decimal_value) + ' ' + space_split_list[1])
            elif len(space_split_list) == 2:
                size_list.append(size)
            elif '/' in space_split_list:
                size_parts = size.split('/')
                size_list.append(size_parts[0].strip())
                size_list.append(size_parts[1].strip())
        else:
            size_list.append(size)
        return size_list

    def calculate_price_per_size(self, price, size):
        """
        Calculates the price per size for a given price and size.

        Args:
            price (float): The price of the item.
            size (str): The size of the item.

        Returns:
            float: The price per size.
        """
        size_list = self.parse_size(size)
        price_per_size = price
        for size in size_list:
            size_int = self.convert_size(size)
            price_per_size = price_per_size / size_int
        return price_per_size